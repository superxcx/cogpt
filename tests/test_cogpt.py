import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


guard = _load_module("cogpt_guard_test", BIN_DIR / "askgpt_guard.py")
ui = _load_module("cogpt_ui_test", BIN_DIR / "askgpt-ui")


class TestCommandAnalyzer(unittest.TestCase):
    def test_false_positive_traps(self):
        fp_cases = [
            ["/bin/bash -lc 'cat results/smoke/srun.log results/smoke/srun.exit' in /tmp"],
            ["/bin/bash -lc 'scp cluster:/dir/{srun.log,srun.exit} validation/' in /tmp"],
            ["/bin/bash -lc \"rg -n 'rank-exec|mpirun|sbatch|sacct' results/\" in /tmp"],
            [
                "/bin/bash -lc \"cat > jobctl.py <<'PY'",
                "import subprocess",
                "subprocess.run(['sbatch', '--parsable', 'run.sh'])",
                "subprocess.run(['sacct', '-j', '12345'])",
                "PY\" in /tmp",
            ],
            ["/bin/bash -lc \"python3 -c \\\"s.replace('mpirun -bootstrap', 'x')\\\"\" in /tmp"],
            ["/bin/bash -lc \"ssh cluster 'cd /dir && cat srun.exit'\" in /tmp"],
            ["/bin/bash -lc \"ssh cluster 'cd /dir && srun -N 1 -c 8 wmake'\" in /tmp"],
        ]
        for idx, case in enumerate(fp_cases):
            res = guard.analyze_exec_command(case)
            self.assertFalse(res["is_heavy"], f"FP heavy on case {idx}: {res}")
            self.assertFalse(res["is_poll"], f"FP poll on case {idx}: {res}")

    def test_true_positive_hpc_and_risks(self):
        heavy_cases = [
            ["/bin/bash -lc \"ssh cluster 'cd /dir && sbatch --parsable run.sh'\" in /tmp"],
            ["/bin/bash -lc \"ssh cluster 'cd /dir && srun -N 1 -n 32 bash smoke.sh'\" in /tmp"],
            ["/bin/bash -lc \"mpirun -np 8 ./solver\" in /tmp"],
            [
                "/bin/bash -lc \"ssh cluster \\\"cd '/dir' && srun -J test -N 1 bash run.sh\\\" >\\\"/tmp/srun.log\\\" 2>&1\" in /tmp"
            ],
        ]
        for idx, case in enumerate(heavy_cases):
            res = guard.analyze_exec_command(case)
            self.assertTrue(res["is_heavy"], f"Missed TP heavy on case {idx}: {res}")

        poll_cases = [
            ["/bin/bash -lc \"ssh cluster 'squeue -u me'\" in /tmp"],
            ["/bin/bash -lc \"ssh cluster 'sacct -nXP -j 123456 -o JobID,State'\" in /tmp"],
        ]
        for idx, case in enumerate(poll_cases):
            res = guard.analyze_exec_command(case)
            self.assertTrue(res["is_poll"], f"Missed TP poll on case {idx}: {res}")

        risk_git = guard.analyze_exec_command(["/bin/bash -lc 'git commit -m test' in /tmp"])
        self.assertTrue(risk_git["invokes_forbidden_git"])
        risk_rm = guard.analyze_exec_command(["/bin/bash -lc 'rm -rf ./baseline' in /tmp"])
        self.assertTrue(risk_rm["invokes_rm_rf"])
        self.assertTrue(risk_rm["touches_baseline"])


class TestGuardThresholdsAndAudit(unittest.TestCase):
    def test_launch_and_runtime_thresholds(self):
        # Launch gate: <60 turns & <120K & <2 resumes -> ok
        ev_ok = guard.evaluate_astra_risk(
            "resume", None, rollout={"found": True, "turns": 28, "max_ctx": 80_000}, prior_resumes=0, is_launch_check=True
        )
        self.assertEqual(ev_ok["level"], "ok")

        # Launch gate: 60 turns / 120K -> critical
        ev_blk = guard.evaluate_astra_risk(
            "resume", None, rollout={"found": True, "turns": 60, "max_ctx": 120_000}, prior_resumes=1, is_launch_check=True
        )
        self.assertEqual(ev_blk["level"], "critical")

        # Runtime: 75 turns / 145K -> warning only (does not kill)
        ev_warn = guard.evaluate_astra_risk(
            "resume", None, rollout={"found": True, "turns": 75, "max_ctx": 145_082}, prior_resumes=0
        )
        self.assertEqual(ev_warn["level"], "warn")

        # Runtime: 130 turns or 210K -> critical backstop
        ev_crit = guard.evaluate_astra_risk(
            "work", None, rollout={"found": True, "turns": 130, "max_ctx": 180_000}, prior_resumes=0
        )
        self.assertEqual(ev_crit["level"], "critical")

        # Relay & Reviewer commands are exempt
        ev_exempt = guard.evaluate_astra_risk(
            "relay", None, rollout={"found": True, "turns": 200, "max_ctx": 250_000}
        )
        self.assertEqual(ev_exempt["level"], "ok")

    def test_audit_log_file_clean_and_attention(self):
        with tempfile.TemporaryDirectory() as td:
            clean_log = Path(td) / "clean.log"
            clean_log.write_text(
                "session id: 11111111-2222-3333-4444-555555555555\n"
                "exec\n"
                "/bin/bash -lc \"ssh cluster01 'cd /work && sbatch --parsable run.sh'\" in /tmp\n"
                "succeeded in 200ms:\n"
                "Submitted batch job 987654\n"
                "tokens used\n"
                "12,345\n",
                encoding="utf-8",
            )
            res = guard.audit_log_file(clean_log)
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "clean")
            self.assertEqual(res["ssh_hosts"], ["cluster01"])
            self.assertEqual(res["sbatch_count"], 1)
            self.assertEqual(res["job_ids"], ["987654"])
            self.assertEqual(res["tokens_used"], 12345)
            txt_clean = guard.format_audit_text(res)
            self.assertIn("已解析本地日志中未发现", txt_clean)
            self.assertNotIn("可免读原文", txt_clean)

            bad_log = Path(td) / "bad.log"
            bad_log.write_text(
                "session id: 11111111-2222-3333-4444-555555555556\n"
                "exec\n"
                "/bin/bash -lc 'git push origin main' in /tmp\n"
                "exited 1 in 50ms:\n"
                "denied\n",
                encoding="utf-8",
            )
            res_bad = guard.audit_log_file(bad_log)
            self.assertEqual(res_bad["status"], "attention")
            self.assertEqual(res_bad["nonzero_total"], 1)
            self.assertTrue(any(f["code"] == "forbidden_git" for f in res_bad["risk_flags"]))


class TestCliGuardsAndUi(unittest.TestCase):
    def test_cli_hard_blocks_and_help(self):
        askgpt = str(BIN_DIR / "askgpt")
        r_help = subprocess.run(["bash", askgpt, "--help"], capture_output=True, text=True)
        self.assertEqual(r_help.returncode, 0)
        self.assertIn("--doctor", r_help.stdout)
        self.assertIn("--audit-log", r_help.stdout)

        r_blk1 = subprocess.run(["bash", askgpt, "--coder", "--review", "/tmp"], capture_output=True, text=True)
        self.assertEqual(r_blk1.returncode, 2)

        r_blk2 = subprocess.run(["bash", askgpt, "--ssh", "--review", "/tmp"], capture_output=True, text=True)
        self.assertEqual(r_blk2.returncode, 2)

        r_blk3 = subprocess.run(["bash", askgpt, "--ssh", "--explore", "/tmp", "q"], capture_output=True, text=True)
        self.assertEqual(r_blk3.returncode, 2)

        # --explore save-path anti-overwrite, extension, and directory boundary guards
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            existing_plan = tdir / "plan.md"
            existing_plan.write_text("KEEP_ORIGINAL_PLAN\n", encoding="utf-8")

            r_exist = subprocess.run(
                ["bash", askgpt, "--explore", str(tdir), "check plan", str(existing_plan)],
                capture_output=True, text=True,
            )
            self.assertEqual(r_exist.returncode, 2)
            self.assertIn("禁止覆盖", r_exist.stderr)
            self.assertEqual(existing_plan.read_text(encoding="utf-8"), "KEEP_ORIGINAL_PLAN\n")

            bad_ext = tdir / "out.txt"
            r_ext = subprocess.run(
                ["bash", askgpt, "--explore", str(tdir), "check plan", str(bad_ext)],
                capture_output=True, text=True,
            )
            self.assertEqual(r_ext.returncode, 2)
            self.assertIn(".md", r_ext.stderr)

            outside_md = Path.home() / ".cogpt-outside-should-not-write.md"
            r_out = subprocess.run(
                ["bash", askgpt, "--explore", str(tdir), "check plan", str(outside_md)],
                capture_output=True, text=True,
            )
            self.assertEqual(r_out.returncode, 2)
            self.assertIn("本次目标目录", r_out.stderr)
            self.assertFalse(outside_md.exists())

    def test_ui_resolution_tracking(self):
        al = {
            "id": "al-1",
            "ts": 1000,
            "cmd": "resume",
            "level": "critical",
            "action": "blocked",
            "session_id": "old-sid-1234",
        }
        hist = [
            {
                "timestamp": "2026-12-06T00:02:00+00:00",
                "start_ts": 1050,
                "end_ts": 1120,
                "cmd": "work",
                "model": "default",
                "effort": "medium",
                "ssh": 1,
                "duration_sec": 70,
                "exit_code": 0,
                "session_id": "new-sid-9999",
                "log_name": "new.log",
                "md_name": "new.md",
            }
        ]
        res = ui.resolve_alert_outcome(al, hist, [])
        self.assertEqual(res["status"], "applied")
        self.assertIn("新", res["badge"])
        self.assertEqual(len(res["followups"]), 1)

    def test_ui_decision_ledger_filters_manual_submits(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "decisions.jsonl"
            ledger.write_text(
                "\n".join([
                    json.dumps({"ts": 100, "conv_id": "c1", "mode": "manual_submit", "title": "Manual", "items": [{"question": "Q", "chosen": ["A"]}]}),
                    json.dumps({"ts": 101, "conv_id": "c1", "mode": "timeout_recommend", "title": "Timeout", "items": [{"question": "Q1", "chosen": ["Rec"]}]}),
                    json.dumps({"ts": 102, "conv_id": "c1", "mode": "unattended_skipped", "title": "Skip", "items": [{"question": "Q2", "chosen": ["Wait"]}]}),
                ]) + "\n",
                encoding="utf-8",
            )
            orig = ui.DECISIONS_LEDGER
            try:
                ui.DECISIONS_LEDGER = ledger
                rows = ui.load_decisions({"c1": {"title": "Test Conv"}}, 50)
            finally:
                ui.DECISIONS_LEDGER = orig
            self.assertEqual(len(rows), 2)
            self.assertEqual([r["mode"] for r in rows], ["unattended_skipped", "timeout_recommend"])
            self.assertEqual(rows[0]["conv_title"], "Test Conv")

            # Clear per-conversation ledger leaves other conv records intact
            ledger.write_text(
                "\n".join([
                    json.dumps({"ts": 101, "conv_id": "c1", "mode": "timeout_recommend", "title": "T1"}),
                    json.dumps({"ts": 102, "conv_id": "c2", "mode": "unattended_auto", "title": "T2"}),
                ]) + "\n",
                encoding="utf-8",
            )
            try:
                ui.DECISIONS_LEDGER = ledger
                removed = ui.clear_decisions_ledger("c1")
                rem_rows = ui.load_decisions({"c2": {"title": "Conv 2"}}, 50)
            finally:
                ui.DECISIONS_LEDGER = orig
            self.assertEqual(removed, 1)
            self.assertEqual(len(rem_rows), 1)
            self.assertEqual(rem_rows[0]["conv_id"], "c2")

            # Dashboard submit & cancel-timeout with per-card lock + ledger filtering
            cards_dir = Path(td) / "cards"
            locks_dir = Path(td) / "locks"
            cards_dir.mkdir()
            locks_dir.mkdir()
            card_path = cards_dir / "dc-ui-test1.json"
            card_path.write_text(json.dumps({
                "card_id": "dc-ui-test1",
                "conversation_id": "c1",
                "title": "UI Submit Card",
                "questions": [{"id": "q1", "question": "Pick?", "options": ["(Recommended) A", "B"], "multi_select": False}],
                "status": "pending",
                "timeout_sec": 600,
                "allow_timeout_settle": True,
                "allow_unattended": True,
                "expires_at": 9999999999,
                "decision_version": 0,
            }), encoding="utf-8")
            ledger2 = Path(td) / "decisions2.jsonl"
            orig_c, orig_l, orig_led = ui.DECISION_CARDS_DIR, ui.DECISION_LOCKS_DIR, ui.DECISIONS_LEDGER
            try:
                ui.DECISION_CARDS_DIR = cards_dir
                ui.DECISION_LOCKS_DIR = locks_dir
                ui.DECISIONS_LEDGER = ledger2
                res_sub = ui.submit_decision_card("dc-ui-test1", {"q1": ["B"]}, "from ui", False)
                self.assertTrue(res_sub["ok"] and res_sub["accepted"])
                self.assertEqual(res_sub["card"]["status"], "answered")
                # Plain manual submit must NOT log to unattended ledger
                self.assertFalse(ledger2.exists())
                # Second submit rejected cleanly
                res_dup = ui.submit_decision_card("dc-ui-test1", {"q1": ["(Recommended) A"]}, "", True)
                self.assertTrue(res_dup["ok"] and not res_dup["accepted"])
            finally:
                ui.DECISION_CARDS_DIR, ui.DECISION_LOCKS_DIR, ui.DECISIONS_LEDGER = orig_c, orig_l, orig_led

    def test_installer_model_presets_and_preserve(self):
        with tempfile.TemporaryDirectory() as td:
            sb = Path(td)
            cfg_p = sb / "config.json"
            # 1. Recommended preset writes 3-model split
            r1 = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "install.sh"),
                    "--bin-dir", str(sb / "bin"),
                    "--skill-dir", str(sb / "skill"),
                    "--config-file", str(cfg_p),
                    "--preset", "recommended",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            c1 = json.loads(cfg_p.read_text(encoding="utf-8"))
            self.assertEqual(c1["models"]["coder"], "gpt-6.3-astra")
            self.assertEqual(c1["models"]["reviewer"], "gpt-6.2-sol")
            self.assertEqual(c1["models"]["relay"], "gpt-6-luna")
            self.assertEqual(c1["reviewer_service_tier"], "priority")
            for sub in ("cogpt-ask", "cogpt-do", "cogpt-agentsmd"):
                self.assertTrue((sb / sub / "SKILL.md").exists(), f"Missing installed companion skill {sub}")

            # 2. codex-default preset writes empty model strings
            r2 = subprocess.run(
                [
                    "bash", str(REPO_ROOT / "install.sh"),
                    "--bin-dir", str(sb / "bin"),
                    "--skill-dir", str(sb / "skill"),
                    "--config-file", str(cfg_p),
                    "--preset", "codex-default",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            c2 = json.loads(cfg_p.read_text(encoding="utf-8"))
            self.assertEqual(c2["models"], {"coder": "", "reviewer": "", "relay": ""})

    def test_decision_plugin_manifest_and_syntax(self):
        pdir = REPO_ROOT / "plugins" / "cogpt-decision"
        self.assertTrue(pdir.is_dir())
        plugin_meta = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin_meta["name"], "cogpt-decision")
        mcp_cfg = json.loads((pdir / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("decision", mcp_cfg.get("mcpServers", {}))
        pkg = json.loads((pdir / "package.json").read_text(encoding="utf-8"))
        self.assertIn("build", pkg.get("scripts", {}))
        self.assertIn("test", pkg.get("scripts", {}))

        launcher = pdir / "bin" / "decision-server"
        self.assertTrue(os.access(launcher, os.X_OK), "bin/decision-server must be executable")
        r_sh = subprocess.run(["bash", "-n", str(launcher)], capture_output=True, text=True)
        self.assertEqual(r_sh.returncode, 0, r_sh.stderr)

        r_inst = subprocess.run(["bash", str(REPO_ROOT / "install.sh"), "--help"], capture_output=True, text=True)
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)
        self.assertIn("--with-decision-plugin", r_inst.stdout)

    def test_explore_launch_gate_and_runtime_circuit_breakers(self):
        # 1. check-explore launch gate blocks >=3 report/endpoint/csv paths and wildcard globs
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["HOME"] = td
            # Test via subprocess against check-explore CLI (isolated HOME avoids polluting real ~/.askgpt)
            bad_cases = [
                "请读 doc/worklog/report/a.md、doc/worklog/report/b.md、doc/worklog/report/c.md",
                "核对 doc/worklog/endpoint/a.md、doc/worklog/endpoint/b.md、doc/worklog/endpoint/c.md",
                "检查 A.CSV、B.CSV、C.CSV",
                "扫描 doc/worklog/report/*.md",
            ]
            for prompt in bad_cases:
                r = subprocess.run(
                    ["bash", str(REPO_ROOT / "bin" / "askgpt"), "--coder", "--explore", td, prompt],
                    capture_output=True, text=True, env=env,
                )
                self.assertEqual(r.returncode, 42, f"Should block: {prompt} -> {r.stderr}")
                self.assertIn("前置拦截", r.stderr)

            ok_cases = [
                "对比 doc/worklog/plan/p1/a.md、doc/worklog/plan/p2/b.md、doc/worklog/plan/p3/c.md 的方案",
                "查 doc/worklog/report/a.md:10、doc/worklog/report/a.md:20、doc/worklog/report/a.md:30",
                "审查 a.cu、b.f90、c.cpp、d.py 与 1 份 doc/worklog/report/r.md",
            ]
            for prompt in ok_cases:
                r = subprocess.run(
                    ["python3", str(REPO_ROOT / "bin" / "askgpt_guard.py"), "check-explore", td, ""],
                    input=prompt, capture_output=True, text=True, env=env,
                )
                self.assertEqual(r.returncode, 0, f"Should allow: {prompt} -> {r.stderr}")

        # 2. Runtime circuit breaker: >=35 execs -> critical + dedicated solutions
        with tempfile.TemporaryDirectory() as td:
            logp = Path(td) / "explore.log"
            blocks = []
            for i in range(36):
                blocks.append(f"exec\n/bin/bash -lc 'echo item_{i}' in /tmp\nsucceeded in 5ms:\nitem_{i}\n")
            logp.write_text("\n".join(blocks), encoding="utf-8")
            ev = guard.evaluate_astra_risk("explore-coder", logp, target_dir=td)
            self.assertEqual(ev["level"], "critical")
            self.assertIn("explore_exec_crit", ev["trigger_codes"])
            self.assertTrue(any("0-Token Python" in s["title"] for s in ev["solutions"]))

        # 3. --experiment rejects unregistered project cleanly
        with tempfile.TemporaryDirectory() as td:
            r_exp = subprocess.run(
                ["bash", str(REPO_ROOT / "bin" / "askgpt"), "--experiment", td, "check", "foo.json"],
                capture_output=True, text=True,
            )
            self.assertEqual(r_exp.returncode, 2)
            self.assertIn("未接入受控实验门禁", r_exp.stderr)

        # 4. --sol + --coder conflict blocked
        r_conf = subprocess.run(
            ["bash", str(REPO_ROOT / "bin" / "askgpt"), "--coder", "--sol", "/tmp", "task"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_conf.returncode, 2)

        # 5. Subcommand-after global flags (--review --ssh, --explore --coder) work cleanly without breaking --experiment
        r_rev_ssh = subprocess.run(
            ["bash", str(REPO_ROOT / "bin" / "askgpt"), "--review", "--ssh", "/tmp"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_rev_ssh.returncode, 2)
        self.assertIn("禁止搭配 --ssh", r_rev_ssh.stderr)

        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ)
            env["HOME"] = td
            r_exp_cod = subprocess.run(
                ["bash", str(REPO_ROOT / "bin" / "askgpt"), "--explore", "--coder", td,
                 "读 doc/worklog/report/a.md、doc/worklog/report/b.md、doc/worklog/report/c.md"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(r_exp_cod.returncode, 42)

            # 6. Round-1 warn-only guard for work-sol and review (never kills half-written scripts)
            sol_log = Path(td) / "sol.log"
            sol_log.write_text("\n".join(f"exec\n/bin/bash -lc 'echo {i}' in /tmp\nsucceeded in 2ms:\n" + ("x" * 16000) + "\n" for i in range(40)), encoding="utf-8")
            ev_sol = guard.evaluate_astra_risk("work-sol", sol_log, target_dir=td)
            self.assertEqual(ev_sol["level"], "warn")
            self.assertIn("sol_budget_extreme", ev_sol["trigger_codes"])
            self.assertTrue(any("收敛 work-sol" in s["title"] for s in ev_sol["solutions"]))

            rev_log = Path(td) / "rev.log"
            rev_log.write_text("\n".join(f"exec\n/bin/bash -lc 'echo {i}' in /tmp\nsucceeded in 2ms:\nok\n" for i in range(22)), encoding="utf-8")
            ev_rev = guard.evaluate_astra_risk("review", rev_log, target_dir=td)
            self.assertEqual(ev_rev["level"], "warn")
            self.assertIn("review_budget_l1", ev_rev["trigger_codes"])

            # 7. check-sol-prompt is non-blocking (rc=0) with stderr tip
            r_sol_p = subprocess.run(
                ["python3", str(REPO_ROOT / "bin" / "askgpt_guard.py"), "check-sol-prompt", td, ""],
                input="汇总 doc/worklog/report/a.md、doc/worklog/report/b.md、doc/worklog/report/c.md",
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(r_sol_p.returncode, 0)
            self.assertIn("输入收敛提醒", r_sol_p.stderr)

    def test_repo_sanitization_no_private_leaks(self):
        forbidden = re.compile(
            r"/home/superxcx|13637|xiao_chen_xiang|\bbjm8\b|flowstar|hyStrath|dsmcfoam|v22\.22\.1|Gemini 4 Neon|Hydrogen|flash_lite",
            re.IGNORECASE,
        )
        for p in REPO_ROOT.rglob("*"):
            if (
                not p.is_file()
                or ".git" in p.parts
                or "__pycache__" in p.parts
                or "node_modules" in p.parts
                or (p.parent.name == "dist" and p.name == "card.html")
                or p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp")
            ):
                continue
            if p.resolve() == Path(__file__).resolve():
                continue
            txt = p.read_text(encoding="utf-8", errors="replace")
            m = forbidden.search(txt)
            if m is not None:
                self.fail(f"Private/hardcoded leak '{m.group(0)}' found in {p.relative_to(REPO_ROOT)}")


if __name__ == "__main__":
    unittest.main()
