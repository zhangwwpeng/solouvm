"""Self-contained static HTML report derived from ``results.json`` (K-08)."""

from __future__ import annotations

import html
import json

from solouvm.model import Job
from solouvm.report.gates import gate_summary
from solouvm.report.inspect import (
    FailureGroup,
    HtmlContext,
    group_failures,
    job_commands,
    job_filter_values,
    known_bugs,
    planned_jobs,
    selected_attempt,
    signature_text,
)
from solouvm.report.json import (
    CATEGORY_ORDER,
    PASS_STATUSES,
    STATUS_ORDER,
    job_duration,
    validate_results_payload,
)

__all__ = ["render_html"]

_CSS = """
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
       margin: 24px; color: #1f2328; background: #ffffff; line-height: 1.5; }
h1, h2 { margin-top: 24px; margin-bottom: 8px; }
.meta { color: #57606a; font-size: 0.92rem; margin-bottom: 16px; }
.cards { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }
.card { border: 1px solid #d0d7de; border-radius: 6px; padding: 10px 16px; min-width: 120px;
        background: #f6f8fa; }
.card .label { font-size: 0.8rem; color: #57606a; text-transform: uppercase; }
.card .val { font-size: 1.3rem; font-weight: 600; }
table { border-collapse: collapse; width: 100%; margin: 12px 0 24px; font-size: 0.9rem; }
th, td { border: 1px solid #d0d7de; padding: 6px 10px; text-align: left; vertical-align: top; }
th { background: #f6f8fa; font-weight: 600; }
code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
            font-size: 0.85rem; }
pre { background: #f6f8fa; padding: 8px; border-radius: 4px; overflow-x: auto; margin: 4px 0; }
.badge { display: inline-block; padding: 2px 7px; border-radius: 12px; font-size: 0.78rem;
         font-weight: 600; }
.st-pass, .st-xfail { background: #dafbe1; color: #116329; }
.st-skip { background: #eaeef2; color: #57606a; }
.st-fail, .st-xpass, .st-false_pass { background: #ffebe9; color: #cf222e; }
.st-timeout, .st-killed, .st-incomplete, .st-error { background: #fff8c5; color: #9a6700; }
details summary { cursor: pointer; color: #0969da; }
.filters { display: flex; flex-wrap: wrap; align-items: end; gap: 12px; margin-bottom: 12px; }
.filters label { display: grid; gap: 4px; }
.filters select { max-width: min(22rem, 82vw); }
.filters button, .copy-command { cursor: pointer; }
.failure-group { border-top: 1px solid #d0d7de; padding: 8px 0; overflow-wrap: anywhere; }
.failure-group ul { margin: 6px 0; }
.group-note { color: #57606a; }
.command { margin: 8px 0; }
tr:target { background: #fff8c5; }
[hidden] { display: none !important; }
""".strip()

_SCRIPT = """
(() => {
    const controls = document.getElementById("job-filters");
    if (controls) {
        const container = document.getElementById("failure-groups");
        const empty = document.getElementById("empty-filter");
        const selects = [...controls.querySelectorAll("select")];
        const groups = [...container.querySelectorAll(".failure-group")].map(group => ({
            group,
            count: group.querySelector(".matched"),
            representative: group.querySelector(".representative"),
            members: [...group.querySelectorAll("li[data-filters]")].map(member => ({
                member, values: JSON.parse(member.dataset.filters),
                link: member.querySelector("a")
            }))
        }));
        const update = () => {
            const selected = selects.filter(select => select.value !== "")
                .map(select => [select.name, JSON.parse(select.value)]);
            for (const entry of groups) {
                const visible = entry.members.filter(({member, values}) => {
                    const match = selected.every(([field, value]) => values[field].includes(value));
                    member.hidden = !match;
                    return match;
                });
                entry.hits = visible.length;
                entry.group.hidden = !entry.hits;
                entry.count.textContent = String(entry.hits);
                if (entry.hits) {
                    const link = visible[0].link;
                    entry.representative.textContent = link.textContent;
                    entry.representative.setAttribute("href", link.getAttribute("href"));
                }
            }
            groups.sort((left, right) => right.hits - left.hits ||
                Number(left.group.dataset.order) - Number(right.group.dataset.order));
            for (const {group} of groups) container.append(group);
            empty.hidden = groups.some(entry => entry.hits);
        };
        controls.addEventListener("change", update);
        document.querySelectorAll(".clear-filters").forEach(button => {
            button.addEventListener("click", () => {
                selects.forEach(select => { select.selectedIndex = 0; });
                update();
                selects[0].focus();
            });
        });
        update();
        controls.hidden = false;
    }
    document.querySelectorAll(".copy-command").forEach(button => {
        button.addEventListener("click", async () => {
            const code = button.parentElement.querySelector("code");
            try {
                await navigator.clipboard.writeText(code.textContent);
                button.textContent = "Copied";
            } catch {
                const range = document.createRange();
                range.selectNodeContents(code);
                const selection = window.getSelection();
                selection.removeAllRanges();
                selection.addRange(range);
            }
        });
        button.hidden = false;
    });
})();
""".strip()


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _badge(status: str) -> str:
    safe = _esc(status)
    cls = f"st-{safe}" if status in STATUS_ORDER else "st-error"
    return f'<span class="badge {cls}">{safe}</span>'


def _filter_select(field: str, label: str, options: list[tuple[str, str]]) -> str:
    items = ['<option value="">All</option>']
    items.extend(
        f'<option value="{_esc(json.dumps(value))}">{_esc(text)}</option>'
        for value, text in options
    )
    return f'<label>{label}<select name="{field}">{"".join(items)}</select></label>'


def _job_link(row: int, job: dict[str, object], *, css: str = "") -> str:
    cls = f' class="{css}"' if css else ""
    return f'<a href="#job-{row}"{cls}>{_esc(job.get("job_id") or f"Job {row}")}</a>'


def _render_groups(groups: list[FailureGroup]) -> list[str]:
    parts = ["<h2>Failure Signatures</h2>"]
    if not groups:
        return [*parts, "<p>No failed jobs.</p>"]

    filters = {row: job_filter_values(job) for group in groups for row, job in group.members}
    cases = sorted({values["case"][0] for values in filters.values()})
    seeds = sorted({seed for values in filters.values() for seed in values["seed"]}, key=int)
    bugs = sorted(
        {
            value.removeprefix("ref:")
            for values in filters.values()
            for value in values["known"]
            if value.startswith("ref:")
        }
    )
    parts.extend(
        [
            '<div id="job-filters" class="filters" hidden>',
            _filter_select("case", "Case", [(case, case or "(unrecorded)") for case in cases]),
            _filter_select("seed", "Seed", [(seed, seed) for seed in seeds]),
            _filter_select(
                "environment",
                "Environment errors",
                [
                    ("only", "Only environment errors"),
                    ("exclude", "Exclude environment errors"),
                ],
            ),
            _filter_select(
                "known",
                "Known bugs",
                [
                    ("has", "Has known bugs"),
                    ("none", "No known bugs"),
                    *((f"ref:{bug}", bug) for bug in bugs),
                ],
            ),
            '<button type="button" class="clear-filters">Clear filters</button></div>',
            '<p id="empty-filter" hidden>No matching failures. '
            '<button type="button" class="clear-filters">Clear filters</button></p>',
            '<div id="failure-groups">',
        ]
    )
    order = {key: rank for rank, key in enumerate(sorted(group.key for group in groups))}
    for group in groups:
        kind, label, *rest = group.key
        row, representative = group.members[0]
        note = ""
        if kind == "signature":
            texts = sorted({signature_text(job) for _, job in group.members})
            text = next((text for text in texts if text), "(no signature text)")
            title = f"<code>{_esc(label)}</code> &middot; {_esc(text)}"
            if len(texts) > 1:
                note = '<p class="group-note">Signature text differs across members.</p>'
        else:
            title = f"No signature &middot; {_esc(label)} / {_esc(rest[0])}"
        representative_link = _job_link(row, representative, css="representative")
        parts.extend(
            [
                f'<details class="failure-group" data-order="{order[group.key]}">',
                f'<summary>{title} &middot; <span class="matched">{len(group.members)}</span>'
                f"/{group.total} &middot; {representative_link}</summary>",
                f"{note}<ul>",
            ]
        )
        for row, job in group.members:
            parts.append(
                f'<li data-filters="{_esc(json.dumps(filters[row]))}">'
                f"{_job_link(row, job)} &middot; {_esc(job.get('case'))} / "
                f"{_esc(job.get('seed'))} {_badge(str(job.get('status') or ''))}</li>"
            )
        parts.append("</ul></details>")
    return [*parts, "</div>"]


def _plan_details(job: Job, context: HtmlContext) -> str:
    fields = {
        "Seed": job.seed,
        "UVM test": job.uvm_test,
        "Params": job.params,
        "Options": job.opts,
        "Timeout (s)": job.timeout_s,
        "Hang timeout (s)": job.hang_s,
        "Build mode": job.build,
        "Build key": context.plan.builds.get(job.build),
    }
    text = "\n".join(
        f"{label}: {json.dumps(value, ensure_ascii=False) if value is not None else 'unrecorded'}"
        for label, value in fields.items()
    )
    return f"<div><strong>Recorded plan</strong><pre>{_esc(text)}</pre></div>"


def render_html(
    payload: dict[str, object],
    *,
    project: str = "solouvm",
    compare: dict[str, object] | None = None,
    include_gate: bool = False,
    context: HtmlContext | None = None,
) -> str:
    """Render a zero-external-dependency static HTML report from ``results.json`` payload."""
    validate_results_payload(payload)
    run_id = str(payload.get("run_id", ""))
    judged_at = str(payload.get("judged_at", ""))
    partial = bool(payload.get("partial", False))
    summary = payload.get("summary")
    summary_dict = summary if isinstance(summary, dict) else {}

    total = int(summary_dict.get("total", 0) or 0)
    passed = int(summary_dict.get("passed", 0) or 0)
    failed = max(0, total - passed)
    duration_s = float(summary_dict.get("duration_s", 0.0) or 0.0)
    by_status = summary_dict.get("by_status")
    by_status_dict = by_status if isinstance(by_status, dict) else {}
    by_category = summary_dict.get("by_category")
    by_category_dict = by_category if isinstance(by_category, dict) else {}
    jobs = [j for j in (payload.get("jobs") or []) if isinstance(j, dict)]
    planned = planned_jobs(run_id, context)

    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{_esc(project)} - {_esc(run_id)}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        f"<h1>{_esc(project)} Regression Report</h1>",
        f'<div class="meta">Run: <code>{_esc(run_id)}</code> &middot; '
        f"Judged: {_esc(judged_at)} &middot; Simulator: {_esc(payload.get('simulator') or '-')}"
        + (" (legacy)" if payload.get("legacy") else "")
        + (" &middot; <strong>PARTIAL</strong>" if partial else "")
        + "</div>",
        *(
            [
                f"<p><strong>WARNING: {_esc(warning)}</strong></p>"
                for warning in (
                    payload.get("build_reuse_warnings") or ["build_reused_unverified=true"]
                )
            ]
            if payload.get("build_reused_unverified")
            else []
        ),
        '<div class="cards">',
        f'<div class="card"><div class="label">Total</div><div class="val">{total}</div></div>',
        f'<div class="card"><div class="label">Passed</div><div class="val">{passed}</div></div>',
        f'<div class="card"><div class="label">Not Passed</div>'
        f'<div class="val">{failed}</div></div>',
        f'<div class="card"><div class="label">Duration</div>'
        f'<div class="val">{duration_s:.3f}s</div></div>',
    ]
    for cat in CATEGORY_ORDER:
        cnt = int(by_category_dict.get(cat, 0) or 0)
        parts.append(
            f'<div class="card"><div class="label">{_esc(cat)}</div>'
            f'<div class="val">{cnt}</div></div>'
        )
    parts.append("</div>")

    status_cells = " ".join(
        f"{_badge(s)} <code>{int(by_status_dict.get(s, 0) or 0)}</code>"
        for s in STATUS_ORDER
        if int(by_status_dict.get(s, 0) or 0) > 0
    )
    if status_cells:
        parts.append(f"<p><strong>By Status:</strong> {status_cells}</p>")

    if include_gate:
        gate_text = "\n".join(gate_summary(payload))
        parts.extend(["<h2>CI Gate</h2>", f"<pre>{_esc(gate_text)}</pre>"])

    if compare is not None:
        parts.append(f"<h2>Comparison vs {_esc(compare.get('baseline_run_id'))}</h2>")
        parts.append("<table><thead><tr><th>Kind</th><th>Jobs</th></tr></thead><tbody>")
        for key, label in (
            ("new_failures", "New Failures"),
            ("newly_fixed", "Newly Fixed"),
            ("still_failing", "Still Failing"),
        ):
            items = [x for x in (compare.get(key) or []) if isinstance(x, dict)]
            desc = ", ".join(_esc(item.get("job_id")) for item in items) or "none"
            parts.append(f"<tr><td>{_esc(label)} ({len(items)})</td><td>{desc}</td></tr>")
        parts.append("</tbody></table>")

    parts.extend(_render_groups(group_failures(jobs)))

    waivers = payload.get("waivers")
    if isinstance(waivers, dict) and any(waivers.get(k) for k in ("used", "unused", "expired")):
        parts.append("<h2>Waivers</h2><ul>")
        for item in waivers.get("used") or []:
            if isinstance(item, dict):
                parts.append(
                    f"<li><strong>Used:</strong> <code>{_esc(item.get('id'))}</code> "
                    f"({int(item.get('lines', 0) or 0)} lines)</li>"
                )
        for item in waivers.get("unused") or []:
            parts.append(f"<li><strong>Unused:</strong> <code>{_esc(item)}</code></li>")
        for item in waivers.get("expired") or []:
            parts.append(f"<li><strong>Expired:</strong> <code>{_esc(item)}</code></li>")
        parts.append("</ul>")

    hints = payload.get("hints")
    if isinstance(hints, list) and hints:
        parts.append("<h2>Hints</h2><ul>")
        for h in hints:
            parts.append(f"<li>{_esc(h)}</li>")
        parts.append("</ul>")

    parts.append("<h2>Jobs</h2>")
    parts.append(
        "<table><thead><tr><th>Job</th><th>Case</th><th>Seed</th><th>Status</th>"
        "<th>Category</th><th>Duration</th><th>Reason &amp; Details</th></tr></thead><tbody>"
    )
    for row, job in enumerate(jobs, start=1):
        status = str(job.get("status", ""))
        dur = job_duration(job)
        details: list[str] = []
        attempt, judged = selected_attempt(job)
        if attempt is not None:
            source = "judged" if judged else "last recorded non-wave attempt"
            details.append(f"<div><strong>Attempt:</strong> try{attempt} ({source})</div>")
        if job.get("flaky"):
            details.append("<div><strong>Flaky:</strong> true</div>")
        first_err = job.get("first_error")
        if isinstance(first_err, dict):
            details.append(
                f"<div><strong>First error (line {_esc(first_err.get('line'))}):</strong> "
                f"<code>{_esc(first_err.get('text'))}</code></div>"
            )
        signature = signature_text(job)
        if signature:
            details.append(f"<div><strong>Signature:</strong> {_esc(signature)}</div>")
        known = known_bugs(job)
        if known:
            details.append(f"<div><strong>Known bugs:</strong> {_esc(', '.join(known))}</div>")
        weak = job.get("weak_signals")
        if isinstance(weak, list) and weak:
            details.append(
                f"<div><strong>Weak signals:</strong> {_esc('; '.join(str(w) for w in weak))}</div>"
            )
        triage = job.get("triage")
        if isinstance(triage, dict):
            details.append(
                f"<div><strong>Triage:</strong> <code>{_esc(triage.get('task'))}</code> "
                f"verdict={_esc(triage.get('verdict'))} "
                f"review={_esc(triage.get('review'))} "
                f"stale={_esc(triage.get('stale'))}</div>"
            )
        plan_job = planned.get(str(job.get("job_id") or ""))
        if plan_job is not None and context is not None:
            details.append(_plan_details(plan_job, context))
        elif status not in PASS_STATUSES:
            details.append("<div>Recorded plan details unavailable.</div>")
        if context is None or plan_job is not None:
            for label, command in job_commands(run_id, job, legacy=bool(payload.get("legacy"))):
                details.append(
                    f'<div class="command"><strong>{label}</strong> '
                    '<button type="button" class="copy-command" hidden>Copy</button>'
                    f"<pre><code>{_esc(command)}</code></pre></div>"
                )

        detail_html = ""
        if details:
            open_attr = " open" if status not in PASS_STATUSES else ""
            detail_html = (
                f"<details{open_attr}><summary>Details</summary>{''.join(details)}</details>"
            )

        parts.append(
            f'<tr id="job-{row}">'
            f"<td><code>{_esc(job.get('job_id'))}</code></td>"
            f"<td>{_esc(job.get('case'))}</td>"
            f"<td>{_esc(job.get('seed'))}</td>"
            f"<td>{_badge(status)}</td>"
            f"<td>{_esc(job.get('category') or '-')}</td>"
            f"<td>{dur:.3f}s</td>"
            f"<td>{_esc(job.get('reason'))}{detail_html}</td>"
            "</tr>"
        )
    parts.append("</tbody></table>")
    parts.extend([f"<script>{_SCRIPT}</script>", "</body>", "</html>", ""])
    return "\n".join(parts)
