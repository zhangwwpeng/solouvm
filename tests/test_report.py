"""Tests for solouvm.report (formats.md §6, §7, K-01..K-12, Task 18)."""

from __future__ import annotations

import json
import os
import re
import shlex
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from threading import Barrier

import pytest

from solouvm.config.schema import GateConfig
from solouvm.errors import ConfigError, InfraError
from solouvm.judge import write_results
from solouvm.model import Result
from solouvm.report import (
    CATEGORY_ORDER,
    PASS_STATUSES,
    STATUS_ORDER,
    compare_results,
    gates,
    job_duration,
    read_results_json,
    render_html,
    render_report,
    results_to_payload,
    write_reports,
)
from solouvm.report.inspect import JobFilters, group_failures, known_bugs, matches_job
from solouvm.report.junit import render_junit

T0 = datetime(2026, 11, 18, 11, 2, 10, tzinfo=timezone.utc)


def test_report_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "current"
    directory.mkdir()
    key = ("smoke", "default", 1)
    policy = GateConfig()
    first_jobs = {key: gates.GateJob("smoke__1", "fail", "design")}
    first = gates._evaluate("pr", policy, first_jobs, {}, "base", 0, [])
    first_record = gates._snapshot_record(first, first_jobs, "current", policy, "0" * 64, "1" * 64)
    snapshot, revisions = gates._revise(directory, first_record, False, [])
    assert snapshot["status"] == "unavailable"
    assert revisions["initial_status"] is None
    assert not (directory / "gates").exists()
    snapshot, revisions = gates._revise(directory, first_record, True, [])
    path = Path(snapshot["path"])
    assert snapshot["status"] == "available"
    assert revisions["initial_status"] == "fail"
    assert revisions["initial_triggers"] == first["triggers"]
    initial_sha256 = gates._digest(path.read_bytes())

    revised_jobs = {key: gates.GateJob("smoke__1", "pass", "pass")}
    revised = gates._evaluate("pr", policy, revised_jobs, {}, "base", 0, [])
    revised_record = gates._snapshot_record(
        revised, revised_jobs, "current", policy, "2" * 64, "1" * 64
    )
    _, revisions = gates._revise(directory, revised_record, True, [])
    diff = revisions["diff_from_initial"]
    assert diff["results_changed"] and diff["status_changed"] and diff["triggers_changed"]
    assert diff["jobs"][0]["initial"]["status"] == "fail"
    assert diff["jobs"][0]["current"]["status"] == "pass"
    assert diff["counts_delta"]["design"] == -1
    assert gates._digest(path.read_bytes()) == initial_sha256

    for changed, expected in (
        ({"thresholds_sha256": "3" * 64}, "thresholds_changed"),
        ({"baseline_run_id": "other"}, "baseline_changed"),
        ({"compare_mode": "judged"}, "compare_mode_changed"),
    ):
        _, revisions = gates._revise(directory, {**revised_record, **changed}, True, [])
        assert revisions["diff_from_initial"] == {"status": "incomparable", "reason": expected}

    corrupted = json.loads(path.read_text())
    corrupted["status"] = "pass"
    path.write_text(json.dumps(corrupted))
    _, revisions = gates._revise(directory, revised_record, True, [])
    assert revisions["diff_from_initial"] == {
        "status": "incomparable",
        "reason": "snapshot_corrupt",
    }
    assert json.loads(path.read_text()) == corrupted

    race = tmp_path / "race"
    race.mkdir()
    race_first = gates._snapshot_record(first, first_jobs, "race", policy, "0" * 64, "1" * 64)
    race_second = gates._snapshot_record(revised, revised_jobs, "race", policy, "2" * 64, "1" * 64)
    original_link = os.link
    barrier = Barrier(2, timeout=5)

    def simultaneous_link(source, target):
        barrier.wait()
        original_link(source, target)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(gates.os, "link", simultaneous_link)
        contenders = [
            pool.submit(gates._revise, race, record, True, [])
            for record in (race_first, race_second)
        ]
        outcomes = [future.result() for future in contenders]
    winner = race / "gates/pr.initial.json"
    assert json.loads(winner.read_text()) in (race_first, race_second)
    assert outcomes[0][1]["initial_status"] == outcomes[1][1]["initial_status"]
    assert list(winner.parent.iterdir()) == [winner]
    race_sha256 = gates._digest(winner.read_bytes())
    gates._revise(race, race_second, True, [])
    assert gates._digest(winner.read_bytes()) == race_sha256


def test_report_gate_fallback_consumes_only_remaining_baseline_jobs() -> None:
    def job(case: str, seed: int, bucket: str) -> gates.GateJob:
        return gates.GateJob(f"{case}__{seed}", bucket, bucket)

    baseline = {
        ("design", "default", 1): job("design", 1, "pass"),
        ("design", "default", 2): job("design", 2, "design"),
        ("design", "default", 3): job("design", 3, "env"),
        ("passed", "default", 1): job("passed", 1, "xfail"),
        ("passed", "default", 2): job("passed", 2, "pass"),
        ("invalid", "default", 1): job("invalid", 1, "incomplete"),
        ("only_exact", "default", 1): job("only_exact", 1, "pass"),
        ("mode", "other", 1): job("mode", 1, "pass"),
    }
    current = {
        ("design", "default", 5): job("design", 5, "design"),
        ("design", "default", 4): job("design", 4, "design"),
        ("design", "default", 1): job("design", 1, "design"),
        ("passed", "default", 3): job("passed", 3, "design"),
        ("invalid", "default", 2): job("invalid", 2, "design"),
        ("only_exact", "default", 1): job("only_exact", 1, "pass"),
        ("only_exact", "default", 2): job("only_exact", 2, "design"),
        ("mode", "default", 1): job("mode", 1, "design"),
    }
    gate = gates._evaluate(
        "pr", replace(GateConfig(), max_missing_baseline_jobs=0), current, baseline, "base", 0, []
    )
    assert gate["scope"] == {
        "current_jobs": 8,
        "baseline_jobs": 8,
        "common_jobs": 5,
        "missing_from_current_jobs": 1,
        "added_in_current_jobs": 3,
        "duplicates": 0,
        "fallback_jobs": 3,
    }
    assert gate["migrations"]["still_failing"] == ["design__4"]
    assert gate["migrations"]["new_design_fail"] == ["design__1", "passed__3"]
    assert gate["migrations"]["unbaselined"] == [
        "design__5",
        "invalid__2",
        "mode__1",
        "only_exact__2",
    ]
    assert gate["triggers"][-1]["jobs"] == ["mode__1"]


def _sample_results() -> list[Result]:
    return [
        Result(
            job_id="a_pass__1",
            case="a_pass",
            seed=1,
            status="pass",
            judged_status="pass",
            raw_status="pass",
            category=None,
            reason="clean",
            attempts=[
                {
                    "try": 1,
                    "status": "pass",
                    "reason": "clean",
                    "duration_s": 1.25,
                    "host": "box1",
                    "log": ".solouvm/runs/R1/a_pass__1/try1/sim.log",
                    "wave": False,
                }
            ],
            repro={
                "make": "make run/a_pass__1",
                "solouvm": "solouvm run --case a_pass --seed 1 --wave",
            },
        ),
        Result(
            job_id="b_xfail__2",
            case="b_xfail",
            seed=2,
            status="xfail",
            judged_status="xfail",
            raw_status="fail",
            category=None,
            reason="UVM_ERROR=1 > 0",
            signature={"id": "deadbeef", "text": "UVM_ERROR expected"},
            attempts=[
                {
                    "try": 1,
                    "status": "xfail",
                    "reason": "UVM_ERROR=1 > 0",
                    "duration_s": 2.0,
                    "host": "box1",
                    "log": ".solouvm/runs/R1/b_xfail__2/try1/sim.log",
                    "wave": False,
                }
            ],
        ),
        Result(
            job_id="c_skip__3",
            case="c_skip",
            seed=3,
            status="skip",
            judged_status="skip",
            raw_status="skip",
            category=None,
            reason="not run: job.facts missing",
        ),
        Result(
            job_id="d_fail1__4",
            case="d_fail1",
            seed=4,
            status="fail",
            judged_status="fail",
            raw_status="fail",
            category="design",
            reason="UVM_ERROR=1 > 0",
            first_error={"line": 42, "text": "UVM_ERROR scb.sv(42): mismatch <tag>"},
            signature={"id": "aaaa1111", "text": "UVM_ERROR scb.sv: mismatch <tag>"},
            known=["d_fail1#1"],
            attempts=[
                {
                    "try": 1,
                    "status": "fail",
                    "reason": "UVM_ERROR=1 > 0",
                    "duration_s": 5.5,
                    "host": "box1",
                    "log": ".solouvm/runs/R1/d_fail1__4/try1/sim.log",
                    "wave": False,
                }
            ],
            repro={
                "make": "make TRY=r1 run/d_fail1__4",
                "solouvm": "solouvm run --case d_fail1 --seed 4 --wave",
            },
        ),
        Result(
            job_id="e_fail2__5",
            case="e_fail2",
            seed=5,
            status="fail",
            judged_status="fail",
            raw_status="fail",
            category="design",
            reason="UVM_ERROR=1 > 0",
            first_error={"line": 10, "text": "UVM_ERROR scb.sv(10): mismatch"},
            signature={"id": "aaaa1111", "text": "UVM_ERROR scb.sv: mismatch <tag>"},
            attempts=[
                {
                    "try": 1,
                    "status": "fail",
                    "reason": "UVM_ERROR=1 > 0",
                    "duration_s": 3.0,
                    "host": "box1",
                    "log": ".solouvm/runs/R1/e_fail2__5/try1/sim.log",
                    "wave": False,
                }
            ],
        ),
        Result(
            job_id="f_timeout__6",
            case="f_timeout",
            seed=6,
            status="timeout",
            judged_status="timeout",
            raw_status="timeout",
            category="execution",
            reason="wall-clock timeout after 30m",
            signature={"id": "timeout|DRV", "text": "timeout|DRV"},
            attempts=[
                {
                    "try": 1,
                    "status": "timeout",
                    "reason": "wall-clock timeout after 30m",
                    "duration_s": 1800.0,
                    "host": "box1",
                    "log": ".solouvm/runs/R1/f_timeout__6/try1/sim.log",
                    "wave": False,
                }
            ],
        ),
        Result(
            job_id="g_false__7",
            case="g_false",
            seed=7,
            status="false_pass",
            judged_status="pass",
            raw_status="pass",
            category="design",
            reason="clean (中文注释)",
            triage={
                "task": "R1/2",
                "verdict": "false_pass",
                "confidence": "high",
                "review": "accepted",
                "stale": False,
                "bugs": [],
                "doc": "docs/debug/R1/2.md",
            },
            attempts=[
                {
                    "try": 1,
                    "status": "pass",
                    "reason": "clean",
                    "duration_s": 0.5,
                    "host": "box1",
                    "log": ".solouvm/runs/R1/g_false__7/try1/sim.log",
                    "wave": False,
                }
            ],
        ),
    ]


def test_write_results_json_determinism_key_order_and_junit(tmp_path: Path) -> None:
    results = _sample_results()
    dir1 = tmp_path / "out1"
    dir2 = tmp_path / "out2"

    write_results(dir1, results, run_id="R1", partial=False, judged_at=T0, project="axi_vip")
    write_results(dir2, results, run_id="R1", partial=False, judged_at=T0, project="axi_vip")

    raw1 = (dir1 / "results.json").read_bytes()
    raw2 = (dir2 / "results.json").read_bytes()
    assert raw1 == raw2
    assert raw1.endswith(b"\n") and not raw1.endswith(b"\n\n")
    text1 = raw1.decode("utf-8")
    assert "中文注释" in text1  # ensure_ascii=False

    data = json.loads(text1)
    assert list(data.keys()) == [
        "schema",
        "run_id",
        "judged_at",
        "partial",
        "summary",
        "jobs",
        "signatures",
        "waivers",
        "hints",
    ]
    assert list(data["summary"]["by_status"].keys()) == list(STATUS_ORDER)
    assert list(data["summary"]["by_category"].keys()) == list(CATEGORY_ORDER)
    assert data["summary"]["passed"] == 3  # pass + xfail + skip
    assert data["summary"]["total"] == 7
    assert data["summary"]["by_category"] == {"design": 3, "execution": 1, "environment": 0}
    # Signatures sorted by count desc (aaaa1111 has count=2, timeout|DRV has count=1)
    assert [s["id"] for s in data["signatures"]] == ["aaaa1111", "timeout|DRV"]
    assert data["signatures"][0]["cases"] == ["d_fail1", "e_fail2"]

    # JUnit XML parseable & accurate mappings
    junit_path = dir1 / "junit.xml"
    tree = ET.parse(junit_path)
    root = tree.getroot()
    assert root.tag == "testsuite"
    assert root.attrib["name"] == "axi_vip"
    cases = {tc.attrib["name"]: tc for tc in root.findall("testcase")}
    assert list(cases["a_pass__1"]) == []
    assert cases["b_xfail__2"].find("system-out") is not None
    assert cases["c_skip__3"].find("skipped") is not None
    assert cases["d_fail1__4"].find("failure") is not None
    assert cases["f_timeout__6"].find("error") is not None
    assert cases["g_false__7"].find("failure") is not None

    # results.txt contains status counts, failures, signatures, slowest jobs
    txt = (dir1 / "results.txt").read_text(encoding="utf-8")
    assert "Summary: 3/7 passed" in txt
    assert "Failures (4):" in txt
    assert "d_fail1__4" in txt
    assert "aaaa1111" in txt and "2" in txt and "d_fail1, e_fail2" in txt
    assert "Slowest jobs" in txt
    assert "f_timeout__6" in txt and "1800.000s" in txt
    assert all(len(ln) <= 100 for ln in txt.splitlines() if " " in ln.strip())


def test_atomic_write_preserves_old_file_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "out"
    results = _sample_results()[:1]
    write_results(out_dir, results, run_id="R1", partial=False, judged_at=T0)
    old_bytes = (out_dir / "results.json").read_bytes()

    orig_write_text = Path.write_text

    def _boom(self: Path, data: str, *args: object, **kwargs: object) -> int:
        if self.name.endswith(".tmp"):
            raise OSError("disk full simulated")
        return orig_write_text(self, data, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", _boom)
    with pytest.raises(InfraError) as exc_info:
        write_results(out_dir, results, run_id="R1", partial=True, judged_at=T0)
    assert exc_info.value.code == "PROVIDER_FAILED"
    assert (out_dir / "results.json").read_bytes() == old_bytes


def test_compare_text_and_self_contained_html_and_read_validation(tmp_path: Path) -> None:
    cur_res = _sample_results()
    base_res = [
        Result(
            job_id="a_pass__1",
            case="a_pass",
            seed=1,
            status="fail",
            judged_status="fail",
            raw_status="fail",
            category="design",
            reason="was broken",
        ),
        Result(
            job_id="d_fail1__4",
            case="d_fail1",
            seed=4,
            status="fail",
            judged_status="fail",
            raw_status="fail",
            category="design",
            reason="still broken",
        ),
        Result(
            job_id="f_timeout__6",
            case="f_timeout",
            seed=6,
            status="pass",
            judged_status="pass",
            raw_status="pass",
            category=None,
            reason="ok",
        ),
    ]
    cur_payload = results_to_payload(cur_res, run_id="R2", partial=False, judged_at=T0)
    base_payload = results_to_payload(base_res, run_id="R1", partial=False, judged_at=T0)

    comp = compare_results(cur_payload, base_payload)
    assert comp["baseline_run_id"] == "R1"
    assert [x["job_id"] for x in comp["newly_fixed"]] == ["a_pass__1"]
    assert [x["job_id"] for x in comp["still_failing"]] == ["d_fail1__4"]
    assert "f_timeout__6" in [x["job_id"] for x in comp["new_failures"]]

    txt = render_report(cur_payload, fmt="text", compare=comp)
    assert "Compare vs R1:" in txt
    assert "Newly fixed (1):" in txt
    assert "a_pass__1" in txt and "fail -> pass" in txt

    # HTML report: self-contained (zero external URLs) and escapes HTML special chars
    xss_payload = results_to_payload(
        [
            Result(
                job_id="xss__1",
                case="xss",
                seed=1,
                status="fail",
                judged_status="fail",
                raw_status="fail",
                category="design",
                reason="<script>alert(1)</script>",
                first_error={"line": 1, "text": "<img src=x onerror=alert(1)>"},
            )
        ],
        run_id="R_XSS",
        partial=False,
        judged_at=T0,
    )
    html_str = render_html(xss_payload, project="proj<1>", compare=comp)
    assert "<!DOCTYPE html>" in html_str
    assert "http://" not in html_str and "https://" not in html_str
    assert "<script>alert(1)</script>" not in html_str
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_str
    assert "&lt;img src=x onerror=alert(1)&gt;" in html_str

    # write_reports with single output_path and multiple formats
    single_html = tmp_path / "custom.html"
    written = write_reports(
        tmp_path / "unused",
        cur_payload,
        formats=("html",),
        project="axi_vip",
        compare=comp,
        output_path=single_html,
    )
    assert written == [single_html]
    assert single_html.is_file()

    # read_results_json validation
    bad_schema = tmp_path / "bad_results.json"
    bad_schema.write_text('{"schema": 99}\n', encoding="utf-8")
    with pytest.raises(ConfigError) as exc_schema:
        read_results_json(bad_schema)
    assert exc_schema.value.code == "CFG_INVALID"

    with pytest.raises(ConfigError) as exc_missing:
        read_results_json(tmp_path / "missing.json")
    assert exc_missing.value.code == "RUN_NOT_FOUND"

    with pytest.raises(ConfigError):
        render_report(cur_payload, fmt="pdf")


@pytest.fixture
def failure_jobs() -> list[dict[str, object]]:
    jobs = []
    for count, signature, category, status in (
        (40, "a", "design", "fail"),
        (25, "b", "design", "fail"),
        (15, None, "design", "fail"),
        (12, None, None, "error"),
        (8, None, "execution", "timeout"),
    ):
        for index in range(count):
            pos = len(jobs)
            case = "beta" if signature == "a" and index % 2 else "alpha"
            job = {
                "job_id": f"{case}__{pos}",
                "case": case,
                "seed": pos + 10,
                "status": status,
                "category": category,
            }
            if signature is not None:
                job["signature"] = {"id": signature, "text": f"{signature} failure"}
            if signature == "a" and index % 4 in (2, 3):
                job["known"] = ["bugs#1", "bugs#1", "other#2"]
            jobs.append(job)
    jobs[2].update(
        seed="0012",
        attempts=[{"try": 2}],
        first_error={"line": 9, "text": "fallback"},
    )
    jobs[3].update(
        attempts=[{"try": 1}],
        chosen_try=1,
        first_error={"line": 17, "text": "judged"},
        signature={"id": "a", "text": "another a failure"},
    )
    jobs[4].update(attempts=[{"try": 1}])
    jobs.extend(
        {**jobs[0], "job_id": status, "status": status, "judged_status": "fail"}
        for status in ("pass", "skip", "xfail")
    )
    return jobs


def test_html_failure_groups_count_order_and_shared_static_links(failure_jobs: list[dict]) -> None:
    groups = group_failures(failure_jobs)
    assert [(group.key, group.total) for group in groups] == [
        (("signature", "a"), 40),
        (("signature", "b"), 25),
        (("unsigned", "design", "fail"), 15),
        (("unsigned", "environment", "error"), 12),
        (("unsigned", "execution", "timeout"), 8),
    ]
    assert (
        sum(len(group.members) for group in groups)
        == sum(job["status"] not in PASS_STATUSES for job in failure_jobs)
        == 100
    )
    assert [row for row, _ in groups[0].members[:3]] == [4, 3, 5]
    assert known_bugs(failure_jobs[2]) == ("bugs#1", "other#2")

    rendered = render_html(
        {
            "schema": 1,
            "run_id": "current",
            "summary": {},
            "jobs": failure_jobs,
            "signatures": [{"id": "stale", "count": 999}],
        }
    )
    assert rendered.count('<details class="failure-group"') == 5
    assert '>40</span>/40 &middot; <a href="#job-4" class="representative">' in rendered
    assert "Signature text differs across members." in rendered
    assert "another a failure" in rendered and "stale" not in rendered
    assert rendered.count(">bugs#1</option>") == 1
    assert "bugs#1, bugs#1" not in rendered
    assert len(re.findall(r'<li data-filters="[^"]+"><a href="#job-(\d+)"', rendered)) == 100
    anchors = set(re.findall(r'<tr id="(job-\d+)">', rendered))
    assert len(anchors) == 103
    assert (
        set(re.findall(r'href="#(job-\d+)"', rendered))
        == {f"job-{row}" for row in range(1, 101)}
        <= anchors
    )
    assert "<h2>CI Gate</h2>" not in rendered and "<script src=" not in rendered
    assert 'id="job-filters" class="filters" hidden' in rendered
    assert 'id="empty-filter" hidden>No matching failures.' in rendered
    assert "<summary>Details</summary>" in rendered


def test_html_failure_filter_intersection_and_representative(failure_jobs: list[dict]) -> None:
    filtered = group_failures(failure_jobs, JobFilters(case="alpha"))
    assert [(group.key, len(group.members), group.total) for group in filtered[:2]] == [
        (("signature", "b"), 25, 25),
        (("signature", "a"), 20, 40),
    ]
    assert filtered[1].members[0][0] == 3
    assert [
        group.key
        for group in group_failures(
            failure_jobs,
            JobFilters(case="beta", environment="exclude", known="has"),
        )
    ] == [("signature", "a")]
    environment = group_failures(failure_jobs, JobFilters(environment="only", known="none"))
    assert [(group.key, len(group.members)) for group in environment] == [
        (("unsigned", "environment", "error"), 12),
    ]
    assert group_failures(failure_jobs, JobFilters(environment="only", known="has")) == []
    filters = JobFilters(case="alpha", seed=" +00012 ", environment="exclude", known="ref:bugs#1")
    assert matches_job(failure_jobs[2], filters)
    assert not matches_job(failure_jobs[3], filters)
    assert [group.members for group in group_failures(failure_jobs, filters)] == [
        [(3, failure_jobs[2])],
    ]
    for seed in ("12x", "0xc", "12.0", "", True):
        assert not matches_job(failure_jobs[2], JobFilters(seed=seed))
    assert not matches_job(failure_jobs[2], JobFilters(case="Alpha"))
    assert not matches_job(failure_jobs[2], JobFilters(known="ref:bugs#"))


def test_html_offline_encodes_filter_data_and_copy_commands() -> None:
    label = 'case<&"\r\n</script><img src=x onerror=alert(1)>'
    job_id = "-job '$();<&\""
    run_id = "run ' &"
    job = {
        "case": label,
        "job_id": job_id,
        "seed": "+007",
        "status": "fail",
        "known": [label, label],
        "chosen_try": 1,
        "attempts": [
            {"try": 1, "log": "../../../private.log"},
            {"try": 3, "wave": True, "log": "/private.log"},
        ],
        "repro": {"solouvm": "solouvm log; echo BAD", "make": "make BAD"},
    }
    payload = {
        "schema": 1,
        "run_id": run_id,
        "summary": {},
        "jobs": [
            job,
            {**job, "job_id": "../foreign"},
            {**job, "job_id": r"foreign\job"},
            {
                **job,
                "job_id": "bad-attempt",
                "chosen_try": None,
                "attempts": [{"try": "../foreign"}],
            },
        ],
    }
    rendered = render_html(payload)
    attrs = re.findall(r'data-filters="([^"]+)"', rendered)
    assert len(attrs) == 4
    assert json.loads(unescape(attrs[0])) == {
        "case": [label],
        "seed": ["7"],
        "environment": ["exclude"],
        "known": ["has", f"ref:{label}"],
    }
    options = [
        json.loads(unescape(value)) for value in re.findall(r'<option value="([^"]+)">', rendered)
    ]
    assert label in options and f"ref:{label}" in options
    assert label not in rendered and "<img" not in rendered
    assert all(text not in rendered for text in ("private.log", "echo BAD", "make BAD"))
    commands = [
        shlex.split(unescape(text))
        for text in re.findall(r"<pre><code>(solouvm [^<]+)</code></pre>", rendered)
    ]
    assert commands == [
        ["solouvm", "log", f"--run={run_id}", "--try", "1", "--", job_id],
        ["solouvm", "wave", f"--run={run_id}", "--try", "3", "--signals", "SIGNAL", "--", job_id],
        ["solouvm", "rerun", f"--run={run_id}", "--failed", "--wave"],
        ["solouvm", "rerun", f"--run={run_id}", "--failed", "--wave"],
    ]
    assert "solouvm log " not in render_html({**payload, "run_id": "../outside"})


def test_job_duration_missing_attempts_and_results_validation(tmp_path: Path) -> None:
    assert job_duration({"job_id": "x__1", "status": "pass"}) == 0.0
    assert job_duration({"job_id": "x__1", "attempts": [{"duration_s": float("nan")}]}) == 0.0

    bad_file = tmp_path / "results.json"
    for bad_payload, expected in (
        ({"schema": 1, "summary": "not-a-dict", "jobs": []}, "'summary' must be an object"),
        (
            {"schema": 1, "summary": {"total": "bad"}, "jobs": []},
            "summary.total must be a non-negative int",
        ),
        (
            {"schema": 1, "summary": {"duration_s": "not-a-number"}, "jobs": []},
            "summary.duration_s must be a finite non-negative number",
        ),
        (
            {"schema": 1, "summary": {"duration_s": float("inf")}, "jobs": []},
            "summary.duration_s must be a finite non-negative number",
        ),
        ({"schema": 1, "summary": {}, "jobs": "not-a-list"}, "'jobs' must be a list of objects"),
        ({"schema": 1, "summary": {}, "jobs": [123]}, "'jobs' must be a list of objects"),
        (
            {"schema": 1, "summary": {}, "jobs": [{"attempts": "bad"}]},
            "job.attempts must be a list of objects",
        ),
    ):
        bad_file.write_text(json.dumps(bad_payload, allow_nan=True), encoding="utf-8")
        with pytest.raises(ConfigError) as exc_read:
            read_results_json(bad_file)
        assert exc_read.value.code == "CFG_INVALID"
        assert expected in exc_read.value.message
        assert "solouvm judge" in (exc_read.value.hint or "")

        for renderer in (
            lambda payload: render_report(payload, fmt="text"),
            lambda payload: render_report(payload, fmt="json"),
            lambda payload: render_report(payload, fmt="junit"),
            lambda payload: render_report(payload, fmt="html"),
            render_junit,
            render_html,
        ):
            with pytest.raises(ConfigError) as exc_render:
                renderer(bad_payload)  # type: ignore[arg-type]
            assert exc_render.value.code == "CFG_INVALID"
            assert expected in exc_render.value.message
            assert "solouvm judge" in (exc_render.value.hint or "")


def test_compare_results_modes() -> None:
    base = results_to_payload(
        [
            Result(
                job_id="a__1",
                case="a",
                seed=1,
                status="pass",
                judged_status="pass",
                raw_status="pass",
                category=None,
                reason="clean",
            )
        ],
        run_id="R1",
        partial=False,
        judged_at=T0,
    )
    cur = results_to_payload(
        [
            Result(
                job_id="a__1",
                case="a",
                seed=1,
                status="false_pass",
                judged_status="pass",
                raw_status="pass",
                category="design",
                reason="triage false_pass",
            )
        ],
        run_id="R2",
        partial=False,
        judged_at=T0,
    )

    comp_status = compare_results(cur, base, mode="status")
    assert [x["job_id"] for x in comp_status["new_failures"]] == ["a__1"]

    comp_judged = compare_results(cur, base, mode="judged")
    assert comp_judged["new_failures"] == []

    with pytest.raises(ConfigError) as exc_mode:
        compare_results(cur, base, mode="bogus")
    assert exc_mode.value.code == "CFG_INVALID"
