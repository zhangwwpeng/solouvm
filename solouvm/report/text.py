"""Plain-text report derived from ``results.json`` (K-01, K-03, K-05, K-06, K-11, K-12)."""

from __future__ import annotations

from solouvm import ui
from solouvm.report.gates import gate_summary
from solouvm.report.json import (
    CATEGORY_ORDER,
    PASS_STATUSES,
    STATUS_ORDER,
    job_duration,
    validate_results_payload,
)
from solouvm.testplan import render_report_testplan

__all__ = ["render_text"]


def _append_wrapped_tokens(
    lines: list[str], prefix: str, items: list[str], max_width: int = 100
) -> None:
    if not items:
        lines.append(f"{prefix}-")
        return
    cont = " " * len(prefix)
    cur = f"{prefix}{items[0]}"
    for item in items[1:]:
        if len(cur) + 2 + len(item) <= max_width:
            cur = f"{cur}  {item}"
        else:
            lines.append(cur)
            cur = f"{cont}{item}"
    lines.append(cur)


def _last_log(job: dict[str, object]) -> str | None:
    attempts = job.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return None
    non_wave = [a for a in attempts if isinstance(a, dict) and not a.get("wave")]
    chosen = job.get("chosen_try")
    target = next(
        (attempt for attempt in non_wave if attempt.get("try") == chosen),
        non_wave[-1] if non_wave else attempts[-1],
    )
    if isinstance(target, dict) and isinstance(target.get("log"), str):
        return target["log"]
    return None


def render_text(
    payload: dict[str, object],
    *,
    compare: dict[str, object] | None = None,
    slow_n: int = 5,
    include_gate: bool = False,
    testplan: dict[str, object] | None = None,
) -> str:
    """Render ``results.txt`` strictly from the ``results.json`` payload."""
    validate_results_payload(payload)
    run_id = str(payload.get("run_id", ""))
    judged_at = str(payload.get("judged_at", ""))
    partial = bool(payload.get("partial", False))
    summary = payload.get("summary")
    summary_dict = summary if isinstance(summary, dict) else {}

    total = int(summary_dict.get("total", 0) or 0)
    passed = int(summary_dict.get("passed", 0) or 0)
    duration_s = float(summary_dict.get("duration_s", 0.0) or 0.0)
    by_status = summary_dict.get("by_status")
    by_status_dict = by_status if isinstance(by_status, dict) else {}
    by_category = summary_dict.get("by_category")
    by_category_dict = by_category if isinstance(by_category, dict) else {}

    lines: list[str] = []
    partial_tag = " [PARTIAL]" if partial else ""
    lines.extend(ui.wrap_prefixed("Run: ", f"{run_id}{partial_tag}  (judged {judged_at})"))
    if payload.get("build_reused_unverified"):
        for warning in payload.get("build_reuse_warnings") or ["build_reused_unverified=true"]:
            for reason in str(warning).splitlines():
                detail = (
                    reason
                    if reason.startswith("hooks.pre_build.trust_no_output ")
                    else ui.one_line_warning(reason)
                )
                lines.extend(ui.wrap_prefixed("WARNING: ", detail))
    if "simulator" in payload or payload.get("legacy"):
        lines.append(
            f"Simulator: {payload.get('simulator') or '-'}"
            + (" (legacy)" if payload.get("legacy") else "")
        )
    pct = f" ({100.0 * passed / total:.1f}%)" if total else ""
    lines.append(f"Summary: {passed}/{total} passed{pct}  duration={duration_s:.3f}s")

    status_parts = [
        f"{s}={int(by_status_dict.get(s, 0) or 0)}"
        for s in STATUS_ORDER
        if int(by_status_dict.get(s, 0) or 0) > 0
    ]
    _append_wrapped_tokens(lines, "Status: ", status_parts)
    cat_parts = [
        f"{c}={int(by_category_dict.get(c, 0) or 0)}"
        for c in CATEGORY_ORDER
        if int(by_category_dict.get(c, 0) or 0) > 0
    ]
    _append_wrapped_tokens(lines, "Categories: ", cat_parts)
    if include_gate:
        lines.extend(["", *gate_summary(payload)])

    jobs = [j for j in (payload.get("jobs") or []) if isinstance(j, dict)]
    failures = [j for j in jobs if str(j.get("status", "")) not in PASS_STATUSES]
    if failures:
        lines.append("")
        lines.append(f"Failures ({len(failures)}):")
        failure_rows: list[list[str]] = []
        detail_blocks: list[list[str]] = []
        for job in failures:
            jid = str(job.get("job_id", ""))
            seed = str(job.get("seed", "-"))
            status = str(job.get("status", ""))
            cat = str(job.get("category") or "-")
            reason = str(job.get("reason", "") or "")
            if job.get("flaky"):
                reason = f"{reason} [flaky]".strip()
            failure_rows.append([jid, status, cat, seed, reason or "-"])

            details: list[str] = []
            log_path = _last_log(job)
            if log_path:
                details.extend(ui.wrap_prefixed("    log: ", log_path))
            first_err = job.get("first_error")
            if isinstance(first_err, dict):
                details.extend(
                    ui.wrap_prefixed(
                        "    first_error: ",
                        f"line {first_err.get('line')}: {first_err.get('text')}",
                    )
                )
            known = job.get("known")
            if isinstance(known, list) and known:
                details.extend(ui.wrap_prefixed("    known: ", ", ".join(str(k) for k in known)))
            triage = job.get("triage")
            if isinstance(triage, dict):
                stale_tag = " (stale)" if triage.get("stale") else ""
                details.extend(
                    ui.wrap_prefixed(
                        "    triage: ",
                        f"{triage.get('task')} {triage.get('verdict')} "
                        f"[{triage.get('review')}]{stale_tag}",
                    )
                )
            repro = job.get("repro")
            if isinstance(repro, dict):
                if repro.get("make"):
                    details.extend(ui.wrap_prefixed("    repro (make): ", str(repro["make"])))
                if repro.get("solouvm"):
                    details.extend(ui.wrap_prefixed("    repro (solouvm): ", str(repro["solouvm"])))
            if details:
                detail_blocks.append([f"  {jid}:", *details])

        lines.append(
            ui.format_table(
                ["JOB", "STATUS", "CAT", "SEED", "REASON"],
                failure_rows,
                right_align=[False, False, False, True, False],
            )
        )
        for block in detail_blocks:
            lines.extend(block)

    signatures = [s for s in (payload.get("signatures") or []) if isinstance(s, dict)]
    if signatures:
        lines.append("")
        lines.append(f"Signatures ({len(signatures)}):")
        sig_rows = [
            [
                str(sig.get("id", "")),
                str(sig.get("count", 0)),
                ", ".join(str(c) for c in (sig.get("cases") or [])) or "-",
                str(sig.get("text", "") or "-"),
            ]
            for sig in signatures
        ]
        lines.append(
            ui.format_table(
                ["ID", "COUNT", "CASES", "TEXT"],
                sig_rows,
                right_align=[False, True, False, False],
            )
        )

    waivers = payload.get("waivers")
    if isinstance(waivers, dict):
        used = waivers.get("used") or []
        unused = waivers.get("unused") or []
        expired = waivers.get("expired") or []
        if used or unused or expired:
            lines.append("")
            lines.append("Waivers:")
            if used:
                used_str = ", ".join(
                    f"{w.get('id')} ({w.get('lines')} lines)" for w in used if isinstance(w, dict)
                )
                lines.extend(ui.wrap_prefixed("  used: ", used_str))
            if unused:
                lines.extend(ui.wrap_prefixed("  unused: ", ", ".join(str(u) for u in unused)))
            if expired:
                lines.extend(ui.wrap_prefixed("  expired: ", ", ".join(str(e) for e in expired)))

    weak_jobs = [
        j for j in jobs if isinstance(j.get("weak_signals"), list) and j.get("weak_signals")
    ]
    if weak_jobs:
        lines.append("")
        lines.append(f"Weak signals ({len(weak_jobs)}):")
        weak_rows = [
            [
                str(job.get("job_id", "")),
                "; ".join(str(s) for s in job["weak_signals"]),  # type: ignore[attr-defined]
            ]
            for job in weak_jobs
        ]
        lines.append(ui.format_table(["JOB", "SIGNALS"], weak_rows))

    if jobs and slow_n > 0:
        ranked = sorted(
            jobs,
            key=lambda j: (-job_duration(j), str(j.get("job_id", ""))),
        )[:slow_n]
        lines.append("")
        lines.append(f"Slowest jobs (top {len(ranked)}):")
        slow_rows = [
            [str(job.get("job_id", "")), f"{job_duration(job):.3f}s", str(job.get("status", ""))]
            for job in ranked
        ]
        lines.append(
            ui.format_table(
                ["JOB", "DURATION", "STATUS"],
                slow_rows,
                right_align=[False, True, False],
            )
        )

    hints = payload.get("hints")
    if isinstance(hints, list) and hints:
        lines.append("")
        lines.append("Hints:")
        for hint in hints:
            lines.extend(ui.wrap_prefixed("  - ", str(hint)))

    if compare is not None:
        lines.append("")
        lines.append(f"Compare vs {compare.get('baseline_run_id')}:")
        for key, label in (
            ("new_failures", "New failures"),
            ("newly_fixed", "Newly fixed"),
            ("still_failing", "Still failing"),
        ):
            items = [x for x in (compare.get(key) or []) if isinstance(x, dict)]
            lines.append(f"  {label} ({len(items)}):")
            if items:
                cmp_rows = [
                    [
                        str(item.get("job_id", "")),
                        (
                            f"{item['prev_status']} -> {item.get('status')}"
                            if item.get("prev_status")
                            else str(item.get("status"))
                        ),
                        str(item.get("reason") or "-"),
                    ]
                    for item in items
                ]
                tbl = ui.format_table(["JOB", "CHANGE", "REASON"], cmp_rows, max_width=96)
                lines.extend(f"    {ln}" for ln in tbl.splitlines())

    if testplan is not None:
        lines.append("")
        lines.append(render_report_testplan(testplan))

    return "\n".join(lines) + "\n"
