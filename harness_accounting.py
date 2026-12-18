"""Read-only local Codex usage accounting and dated price conversion."""

import argparse
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path

TOKEN_KEYS = (
    "input_tokens", "cached_input_tokens", "cache_write_input_tokens",
    "output_tokens", "reasoning_output_tokens", "total_tokens",
)
RATE_KEYS = ("input", "cached_input", "output")
PRICE_UNITS = ("codex_credits_per_million", "api_usd_per_million")
WINDOWS = {300: "5h", 10080: "weekly"}


def cli_time(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError
        return stamp.astimezone(timezone.utc)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timestamp must include a UTC offset") from exc


def nonnegative(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"invalid numeric value {value!r}") from exc
    if not number.is_finite() or number < 0:
        raise ValueError(f"invalid nonnegative value {value!r}")
    return number


def token_values(usage):
    result = {key: int(usage.get(key) or 0) for key in TOKEN_KEYS}
    if "total_tokens" not in usage:
        result["total_tokens"] = result["input_tokens"] + result["output_tokens"]
    if min(result.values()) < 0 or result["cached_input_tokens"] > result["input_tokens"]:
        raise ValueError("invalid token counters")
    return result


def read_rollout(path):
    rollout = {"path": str(path), "session_id": path.stem, "counts": [], "records": [],
               "samples": [], "invalid_events": 0, "uncovered_baselines": 0}
    previous_total = None
    response_ids = set()
    turns = {}
    model, effort = None, None
    with path.open(encoding="utf-8") as file:
        for line_number, line in enumerate(file, 1):
            if not any(marker in line for marker in (
                '"session_meta"', '"turn_context"', '"token_usage_record"',
                '"token_count"', '"rate_limits"',
            )):
                continue
            try:
                record = json.loads(line)
                payload = record.get("payload") or {}
                kind = record.get("type")
                if kind == "session_meta":
                    rollout["session_id"] = payload.get("id") or rollout["session_id"]
                    continue
                if kind == "turn_context":
                    model = payload.get("model") or model
                    effort = payload.get("effort") or payload.get("reasoning_effort")
                    if payload.get("turn_id"):
                        turns[payload["turn_id"]] = (model, effort)
                    continue
                stamp = record.get("timestamp")
                if not stamp:
                    continue
                stamp = cli_time(stamp)
                context_model, context_effort = turns.get(payload.get("turn_id"), (model, effort))
                if kind == "token_usage_record":
                    response_id = payload.get("response_id")
                    if response_id and response_id in response_ids:
                        continue
                    if payload.get("usage"):
                        rollout["records"].append((
                            stamp, line_number, payload.get("model") or context_model,
                            context_effort, token_values(payload["usage"]),
                        ))
                        if response_id:
                            response_ids.add(response_id)
                    continue
                event = payload.get("type") if kind == "event_msg" else kind
                if event not in ("token_count", "rate_limits"):
                    continue
                limits = payload.get("rate_limits")
                if event == "rate_limits" and limits is None:
                    limits = payload
                if limits:
                    for slot in ("primary", "secondary"):
                        sample = limits.get(slot) or {}
                        window = WINDOWS.get(sample.get("window_minutes"))
                        if window and sample.get("used_percent") is not None:
                            rollout["samples"].append((
                                stamp, line_number, limits.get("limit_id") or "unknown",
                                window, sample.get("resets_at"), nonnegative(sample["used_percent"]),
                            ))
                info = payload.get("info") or {}
                if not info:
                    continue
                raw_total = info.get("total_token_usage")
                raw_last = info.get("last_token_usage")
                if not raw_total:
                    # A token_count event with only last counters has no reliable
                    # way to distinguish repeats from equally sized responses.
                    rollout["invalid_events"] += 1
                    continue
                total = token_values(raw_total)
                last = token_values(raw_last) if raw_last else None
                if previous_total is None:
                    usage = last if last is not None else total
                    if last is None or usage != total:
                        rollout["uncovered_baselines"] += 1
                elif any(total[key] < previous_total[key] for key in TOKEN_KEYS):
                    usage = last if last is not None else total
                    if last is None or usage != total:
                        rollout["uncovered_baselines"] += 1
                else:
                    usage = {key: total[key] - previous_total[key] for key in TOKEN_KEYS}
                    if usage["cached_input_tokens"] > usage["input_tokens"]:
                        raise ValueError("cached input delta exceeds input delta")
                previous_total = total
                if any(usage.values()):
                    rollout["counts"].append((stamp, line_number, context_model, context_effort, usage))
            except (argparse.ArgumentTypeError, AttributeError, TypeError, ValueError):
                rollout["invalid_events"] += 1
    rollout["lines"] = line_number if "line_number" in locals() else 0
    return rollout


def load_rate_sheet(path):
    rates = []
    for row in json.loads(path.read_text(encoding="utf-8"))["rates"]:
        start = date.fromisoformat(row["effective_from"])
        end = date.fromisoformat(row["effective_until"]) if row.get("effective_until") else None
        if end and end <= start:
            raise ValueError("rate effective_until must follow effective_from")
        if not row["model"] or not row["source"]:
            raise ValueError("rate model and source are required")
        for units in PRICE_UNITS:
            if units in row:
                rates.append((
                    row["model"], units, start, end, row["source"],
                    tuple(nonnegative(row[units][name]) for name in RATE_KEYS),
                ))
    if len({row[:3] for row in rates}) != len(rates):
        raise ValueError("duplicate rate model, units and effective_from")
    return rates


def convert(events, rates, usd_jpy):
    estimates = {}
    for units in PRICE_UNITS:
        value = Decimal(0)
        unpriced = 0
        sources = set()
        for stamp, _, model, _, usage in events:
            event_day = stamp.date()
            matches = [row for row in rates
                       if row[:2] == (model, units) and row[2] <= event_day
                       and (row[3] is None or event_day < row[3])]
            if not matches or usage["cache_write_input_tokens"]:
                unpriced += 1
                continue
            _, _, start, end, source, prices = max(matches, key=lambda row: row[2])
            sources.add((model, start.isoformat(), end.isoformat() if end else "", source))
            cached = usage["cached_input_tokens"]
            tokens = (usage["input_tokens"] - cached, cached, usage["output_tokens"])
            value += sum(count * price for count, price in zip(tokens, prices)) / 1_000_000
        complete = len(events) > 0 and not unpriced
        estimates[units.removesuffix("_per_million")] = {
            "status": "estimated" if complete else "partial" if unpriced < len(events) else "unavailable",
            "value": str(value) if complete else None,
            "priced_subtotal": str(value) if unpriced < len(events) else None,
            "unpriced_records": unpriced,
            "rates": [{"model": m, "effective_from": start, "effective_until": end or None,
                       "source": source} for m, start, end, source in sorted(sources)],
        }
        if units == "api_usd_per_million":
            jpy = value * usd_jpy if usd_jpy is not None else None
            estimates["api_jpy"] = {
                "status": "estimated" if complete and jpy is not None else "unavailable",
                "value": str(jpy) if complete and jpy is not None else None,
                "usd_jpy_assumed": str(usd_jpy) if usd_jpy is not None else None,
            }
    return estimates


def quota_report(samples, in_scope):
    windows = defaultdict(list)
    for stamp, line, limit_id, window, resets_at, percent, path, session_id in samples:
        if not in_scope(stamp):
            continue
        windows[(limit_id, window)].append((stamp, line, resets_at, percent, path, session_id))
    result = []
    for (limit_id, window), observations in sorted(windows.items()):
        points = []
        previous = None
        observed_increase = Decimal(0)
        for stamp, line, resets_at, percent, path, session_id in sorted(
            observations, key=lambda sample: sample[0],
        ):
            point = (resets_at, percent)
            if point == previous:
                continue
            delta = None
            if previous and resets_at is not None and resets_at == previous[0] and percent >= previous[1]:
                delta = percent - previous[1]
                observed_increase += delta
            points.append({
                "time": stamp.isoformat(), "resets_at": resets_at, "used_percent": str(percent),
                "delta_percentage_points": str(delta) if delta is not None else None,
                "path": path, "line": line, "session_id": session_id,
            })
            previous = point
        result.append({
            "limit_id": limit_id, "window": window, "status": "observed_account_snapshots",
            "observed_increase_percentage_points": str(observed_increase) if any(
                point["delta_percentage_points"] is not None for point in points
            ) else None,
            "points": points,
        })
    return result


def report(paths, rates, usd_jpy=None, receipt=None, since=None, until=None):
    if since and until and since >= until:
        raise ValueError("--until must follow --since")

    def in_scope(stamp):
        return (since is None or stamp >= since) and (until is None or stamp < until)

    sessions = {}
    for path in dict.fromkeys(path.resolve() for path in paths):
        rollout = read_rollout(path)
        existing = sessions.get(rollout["session_id"])
        if existing is None or rollout["lines"] > existing["lines"]:
            sessions[rollout["session_id"]] = rollout
    groups = defaultdict(list)
    evidence = []
    samples = []
    for session_id, rollout in sessions.items():
        source = "token_usage_record" if rollout["records"] else "token_count"
        events = [event for event in rollout["records"] or rollout["counts"] if in_scope(event[0])]
        path = rollout["path"]
        samples.extend((*entry, path, session_id) for entry in rollout["samples"])
        for entry in events:
            groups[(entry[2], entry[3])].append(entry)
        lines = [event[1] for event in events]
        counts = [event for event in rollout["counts"] if in_scope(event[0])]
        coverage_gap = source == "token_usage_record" and (
            sum(event[4]["total_tokens"] for event in counts)
            > sum(event[4]["total_tokens"] for event in events)
        )
        evidence.append({
            "session_id": session_id, "path": path, "source": source if events else None,
            "records": len(events), "first_line": min(lines, default=None),
            "last_line": max(lines, default=None), "invalid_events": rollout["invalid_events"],
            "incomplete_cumulative_baselines": rollout["uncovered_baselines"],
            "cumulative_tokens_exceed_response_records": coverage_gap,
        })

    def sum_usage(events):
        return {key: sum(event[4][key] for event in events) for key in TOKEN_KEYS}

    events = [event for group in groups.values() for event in group]
    incomplete = any(item["invalid_events"] or item["cumulative_tokens_exceed_response_records"]
                     or (item["source"] == "token_count" and item["incomplete_cumulative_baselines"])
                     for item in evidence)
    observed = None
    if receipt is not None:
        supplied = json.loads(receipt.read_text(encoding="utf-8"))
        observed = {"status": "user_supplied", "file": str(receipt.resolve()),
                    "amount": str(nonnegative(supplied["amount"])),
                    "currency": supplied["currency"], "source": supplied["source"]}
        if "credits" in supplied:
            observed["credits"] = str(nonnegative(supplied["credits"]))
    return {
        "usage": {"status": "observed" if events else "unavailable",
                  "potential_coverage_gap": bool(incomplete),
                  "tokens": sum_usage(events) if events else None},
        "by_model": [{"model": model, "effort": effort, "records": len(group),
                      "tokens": sum_usage(group), "estimates": convert(group, rates, usd_jpy)}
                     for (model, effort), group in groups.items()],
        "evidence": evidence, "estimates": convert(events, rates, usd_jpy),
        "quota": quota_report(samples, in_scope),
        "quota_status": "observed_account_snapshots" if any(
            in_scope(sample[0]) for sample in samples
        ) else "unavailable",
        "receipt": observed or {"status": "unavailable"},
    }


def command(args):
    try:
        result = report(args.logs, load_rate_sheet(args.rates) if args.rates else [],
                        nonnegative(args.usd_jpy) if args.usd_jpy is not None else None,
                        args.receipt, args.since, args.until)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        args.accounting_parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def register_parser(subparsers):
    parser = subparsers.add_parser("accounting", help="account for local Codex rollout usage")
    parser.add_argument("logs", nargs="+", type=Path, help="local rollout JSONL paths")
    parser.add_argument("--rates", type=Path, help="dated price sheet JSON")
    parser.add_argument("--usd-jpy", help="assumed JPY per USD for the API estimate")
    parser.add_argument("--receipt", type=Path, help="user-supplied purchase receipt JSON")
    parser.add_argument("--since", type=cli_time, help="inclusive ISO 8601 timestamp")
    parser.add_argument("--until", type=cli_time, help="exclusive ISO 8601 timestamp")
    parser.set_defaults(func=command, accounting_parser=parser)
