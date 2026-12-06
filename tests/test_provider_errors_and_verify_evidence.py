"""v0.1.2: verify output kept as audit evidence, and clean exit code 3 on provider errors.
All model calls are mocked."""

import json

from foundry import ModelWrapper, RateLimited
from foundry.adapters import ProviderError
from foundry.cli import EXIT_PROVIDER_ERROR, PROBE_PROMPT, _probe, main
from test_integration import new_file
from test_runners_cli import git, proj, runners, task  # noqa: F401

LOGIN_EXPIRED = ProviderError("claude error (status 401): OAuth token has expired. Please run /login")


def _fail(prompt):
    raise LOGIN_EXPIRED


def test_verify_writes_evidence_and_keeps_only_the_last_attempt(proj):
    def claude(prompt):
        if "Agent 2: PR Reviewer" in prompt:
            return "VERDICT: APPROVE\nok"
        if "Agent 4: Gap Analyzer" in prompt:
            prompts.append(prompt)
            return "# Gap Report\n| R-001 | met | x |\n"
        return new_file("hello.txt", "good" if "commands.test failed" in prompt else "bad")

    prompts = []
    (proj / "project.yaml").write_text(
        'name: p\ncommands:\n  build: "test -f hello.txt"\n  test: "grep good hello.txt"\n'
        '  smoke: "echo smoke-ok"\nhas_ui: false\nmodels:\n  fallback: m\nlimits:\n  review_retry_cap: 2\n'
    )
    git(proj, "commit", "-qam", "add build and test")
    prov = (claude, lambda p: "", "m")
    assert main(["run", str(proj), "--no-wait"], providers=prov) == 0

    ev = proj / "logs" / "evidence" / "T-001" / "verify"
    assert sorted(p.name for p in ev.iterdir()) == ["build", "test"]
    assert (ev / "test" / "command.txt").read_text() == "grep good hello.txt\n"
    assert (ev / "test" / "exit_code.txt").read_text() == "0\n"  # attempt 1 failed with exit 1; not kept
    assert (ev / "test" / "stdout.txt").read_text() == "good\n"
    assert (ev / "build" / "stderr.txt").read_text() == ""
    assert (proj / "logs" / "evidence" / "T-001" / "command.txt").read_text() == "echo smoke-ok\n"

    assert main(["audit", str(proj)], providers=prov) == 0
    p = prompts[0]
    assert "--- T-001\ncommand: echo smoke-ok" in p
    assert "--- T-001/verify/test (verify evidence)\ncommand: grep good hello.txt\nexit code: 0" in p
    assert "--- T-001/verify/build (verify evidence)" in p
    assert "T-001/verify/test" in (proj / "logs" / "gap-report.md").read_text()


def test_verify_failure_clears_stale_steps_from_earlier_attempt(proj):
    r, _ = runners(proj, lambda p: "")
    stale = proj / "logs" / "evidence" / "T-001" / "verify" / "test"
    stale.mkdir(parents=True)
    (stale / "exit_code.txt").write_text("0\n")
    r.cfg["commands"].update(build="exit 4", test="true")
    git(proj, "branch", "work")

    ok, _ = r.verify(task(proj), "work")
    assert not ok
    ev = proj / "logs" / "evidence" / "T-001" / "verify"
    assert [p.name for p in ev.iterdir()] == ["build"]
    assert (ev / "build" / "exit_code.txt").read_text() == "4\n"


def test_run_provider_error_exits_3_with_login_hint_and_saves_state(proj, capsys):
    assert main(["run", str(proj), "--no-wait"], providers=(_fail, lambda p: "", "m")) == EXIT_PROVIDER_ERROR
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "model call failed: claude error (status 401)" in err
    assert "claude auth login" in err and "claude setup-token" in err
    st = json.loads((proj / "logs" / "state.json").read_text())
    assert "status 401" in st["last_error"]
    assert (proj / "logs" / "status.md").exists()


def test_audit_provider_error_exits_3(proj, capsys):
    assert main(["audit", str(proj)], providers=(_fail, lambda p: "", "m")) == EXIT_PROVIDER_ERROR
    assert "claude auth login" in capsys.readouterr().err


def test_startup_probe_fails_fast_before_any_work(proj, capsys):
    calls = []

    def claude(prompt):
        calls.append(prompt)
        raise LOGIN_EXPIRED

    prov = (claude, lambda p: "", "m")
    assert main(["run", str(proj), "--no-wait"], providers=prov, probe=True) == EXIT_PROVIDER_ERROR
    assert main(["audit", str(proj)], providers=prov, probe=True) == EXIT_PROVIDER_ERROR
    assert calls == [PROBE_PROMPT, PROBE_PROMPT]
    assert not (proj / "logs" / "T-001").exists()  # no task attempt started


def test_probe_skipped_when_paused_and_ignores_rate_limit(tmp_path):
    calls = []

    def limited(prompt):
        calls.append(prompt)
        raise RateLimited(60)

    w = ModelWrapper(limited, lambda p: "", tmp_path / "state.json")
    _probe(w)  # a rate limit is not a provider error: no raise, normal tier logic handles it
    assert calls == [PROBE_PROMPT]

    w.set_meta(paused_task="T-001")
    _probe(w)
    w.set_meta(paused_task="", tier="fallback", resume_at=w.clock() + 600)
    _probe(w)
    assert calls == [PROBE_PROMPT]
