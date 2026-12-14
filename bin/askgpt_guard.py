#!/usr/bin/env python3
"""Shared Coder cost/safety guardrail, 0-token log auditor, and official quota engine for cogpt."""

import csv
import datetime
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

STATE_DIR = Path.home() / ".askgpt"
ACTIVE_DIR = STATE_DIR / "active"
HISTORY_TSV = STATE_DIR / "history.tsv"
ALERTS_FILE = STATE_DIR / "alerts.jsonl"
GUARD_CFG_FILE = STATE_DIR / "guard_config.json"
USER_CFG_FILE = STATE_DIR / "config.json"
QUOTA_CACHE_FILE = STATE_DIR / "quota_cache.json"
CODEX_SESSIONS_DIR = Path.home() / ".codex" / "sessions"


def _codex_sessions_dirs() -> list:
    dirs = []
    win_candidates = []
    try:
        users_root = Path("/mnt/c/Users")
        if users_root.is_dir():
            for u in sorted(users_root.iterdir()):
                cand = u / ".codex" / "sessions"
                if cand.is_dir():
                    win_candidates.append(cand)
    except OSError:
        pass
    backend = os.environ.get("ASKGPT_BACKEND", "wsl").strip().lower()
    ordered = (win_candidates + [CODEX_SESSIONS_DIR]) if backend == "win" else ([CODEX_SESSIONS_DIR] + win_candidates)
    for d in ordered:
        try:
            if d.is_dir() and d not in dirs:
                dirs.append(d)
        except OSError:
            pass
    return dirs

_QUOTA_LOCK = threading.Lock()
_QUOTA_MEM = {"mtime_ns": 0, "mono": 0.0, "data": None}
_QUOTA_REFRESHING = False

EXEC_STATUS_RE = re.compile(r"^\s*(succeeded in (\d+)ms|exited (\d+) in (\d+)ms):?\s*$")
SESSION_RE = re.compile(r"^session id:\s*(\S+)", re.MULTILINE)
SID_IN_FILENAME_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")

DEFAULT_THRESHOLDS = {
    "resume_warn": 2,
    "resume_crit": 3,           # Launch gate blocks starting the 3rd resume (prior_resumes >= 2)
    "heavy_test_warn": 2,
    "heavy_test_crit": 4,
    "poll_warn": 2,
    "poll_crit": 4,
    "test_or_poll_warn": 3,
    "test_or_poll_crit": 5,
    "big_read_bytes": 32768,    # 32 KiB single exec stdout warning threshold
    "single_read_warn": 32768,  # 32 KiB single exec stdout warning (never kills)
    "single_read_crit": 327680, # 320 KiB single exec emergency backstop (catches raw log dumps)
    "cum_read_warn": 131072,    # 128 KiB cumulative stdout warning
    "cum_read_summary": 262144, # 256 KiB cumulative -> switch to targeted summary warning
    "cum_read_crit": 524288,    # 512 KiB cumulative emergency backstop
    "launch_resume_ctx_crit": 120_000,  # Launch gate: block --resume if prior session already >=120K
    "launch_resume_turns_crit": 60,     # Launch gate: block --resume if prior session already >=60 turns
    "ctx_warn": 145_000,        # Yellow warning threshold
    "ctx_crit": 210_000,        # Trial runtime backstop for bundled coding
    "turns_warn": 75,           # Yellow warning threshold
    "turns_crit": 130,          # Trial runtime backstop for bundled coding
    "large_uncached_warn": 2,   # Warning only (normal new material reads can also exceed 15K)
    # Dedicated explore-coder / explore-astra graduated warnings & hard circuit breakers
    "explore_prompt_reports_crit": 3, # Launch gate: block >=3 report/log/endpoint/evidence/csv paths without --allow-reports
    "explore_exec_l1": 15,
    "explore_exec_l2": 25,
    "explore_exec_crit": 35,          # Hard auto-kill: read-only explore should batch commands
    "explore_cum_crit": 262144,       # 256 KiB hard auto-kill for read-only explore
    "explore_loop_exec": 20,          # Loop auto-kill once >=20 execs and repeat_min hits in window
    "explore_repeat_window": 10,
    "explore_repeat_min": 4,
    # Round-1 observe/warn-only budgets for work-sol / test / review / recheck / explore (never kills half-written scripts)
    "sol_exec_l1": 20,
    "sol_exec_l2": 35,
    "sol_cum_l1": 131072,             # 128 KiB
    "sol_cum_l2": 262144,             # 256 KiB
    "review_exec_l1": 20,
    "review_cum_l1": 131072,          # 128 KiB
}

DEFAULT_USER_CONFIG = {
    "models": {
        "coder": "",
        "reviewer": "",
        "relay": "",
    },
    "efforts": {
        "work": "high",
        "work_sol": "low",
        "resume": "low",
        "explore": "medium",
        "explore_coder": "medium",
        "test": "low",
        "review": "medium",
        "recheck": "medium",
        "relay": "medium",
        "check": "low",
    },
    "reviewer_service_tier": "priority",
    "ephemeral_default": "auto",
    "extra_solver_keywords": [],
}


def load_user_config() -> dict:
    """Load optional ~/.askgpt/config.json merged with safe defaults."""
    cfg = {
        "models": dict(DEFAULT_USER_CONFIG["models"]),
        "efforts": dict(DEFAULT_USER_CONFIG["efforts"]),
        "reviewer_service_tier": DEFAULT_USER_CONFIG["reviewer_service_tier"],
        "ephemeral_default": DEFAULT_USER_CONFIG["ephemeral_default"],
        "extra_solver_keywords": [],
        "thresholds": dict(DEFAULT_THRESHOLDS),
    }
    if USER_CFG_FILE.is_file():
        try:
            raw = json.loads(USER_CFG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("models"), dict):
                    for k in ("coder", "reviewer", "relay"):
                        if isinstance(raw["models"].get(k), str):
                            cfg["models"][k] = raw["models"][k].strip()
                if isinstance(raw.get("efforts"), dict):
                    for k in cfg["efforts"]:
                        v = raw["efforts"].get(k)
                        if v in ("low", "medium", "high", "xhigh", "max"):
                            cfg["efforts"][k] = v
                if isinstance(raw.get("reviewer_service_tier"), str):
                    tier = raw["reviewer_service_tier"].strip().lower()
                    if tier == "fast":
                        tier = "priority"
                    if tier in ("default", "priority", "ultrafast"):
                        cfg["reviewer_service_tier"] = tier
                if isinstance(raw.get("ephemeral_default"), (str, int, bool)):
                    cfg["ephemeral_default"] = str(raw["ephemeral_default"]).lower()
                if isinstance(raw.get("extra_solver_keywords"), list):
                    cfg["extra_solver_keywords"] = [
                        str(x).strip().lower() for x in raw["extra_solver_keywords"] if str(x).strip()
                    ]
                if isinstance(raw.get("thresholds"), dict):
                    for k, v in raw["thresholds"].items():
                        if k in cfg["thresholds"] and isinstance(v, (int, float)) and v > 0:
                            cfg["thresholds"][k] = int(v)
        except (OSError, json.JSONDecodeError):
            pass
    env_kw = os.environ.get("COGPT_SOLVER_KEYWORDS", "").strip()
    if env_kw:
        for item in env_kw.split(","):
            s = item.strip().lower()
            if s and s not in cfg["extra_solver_keywords"]:
                cfg["extra_solver_keywords"].append(s)
    return cfg


USER_CONFIG = load_user_config()
THRESHOLDS = dict(USER_CONFIG["thresholds"])


def load_guard_config() -> dict:
    cfg = {"auto_kill": True}
    if GUARD_CFG_FILE.is_file():
        try:
            raw = json.loads(GUARD_CFG_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and "auto_kill" in raw:
                cfg["auto_kill"] = bool(raw["auto_kill"])
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def save_guard_config(cfg: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = GUARD_CFG_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps({"auto_kill": bool(cfg.get("auto_kill", True))}, indent=2), encoding="utf-8")
        os.replace(tmp, GUARD_CFG_FILE)
    except OSError:
        pass


def count_prior_resumes(session_id: str) -> int:
    if not session_id or session_id == "none" or not HISTORY_TSV.is_file():
        return 0
    cnt = 0
    try:
        with HISTORY_TSV.open("r", encoding="utf-8", errors="replace", newline="") as f:
            for r in csv.DictReader(f, delimiter="\t"):
                if r.get("session_id") == session_id and r.get("cmd") == "resume":
                    cnt += 1
    except OSError:
        pass
    return cnt


def find_rollout_metrics(session_id: str) -> dict:
    empty = {
        "found": False, "turns": 0, "max_ctx": 0, "gross_tokens": 0,
        "uncached_tokens": 0, "output_tokens": 0, "large_uncached_turns": 0,
    }
    if not session_id or session_id == "none":
        return empty
    fp = None
    for sdir in _codex_sessions_dirs():
        try:
            for p in sdir.rglob(f"*{session_id}*.jsonl"):
                if p.is_file():
                    fp = p
                    break
        except OSError:
            continue
        if fp:
            break
    if not fp:
        return empty

    turns = 0
    max_ctx = 0
    large_uncached = 0
    last_tu = None
    seen_first = False
    try:
        with fp.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"token_count"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                pinfo = (obj.get("payload") or {}).get("info")
                if not pinfo:
                    continue
                tu = pinfo.get("total_token_usage") or {}
                if tu == last_tu:
                    continue
                last_tu = tu
                turns += 1
                lu = pinfo.get("last_token_usage") or {}
                inp = int(lu.get("input_tokens") or 0)
                cac = int(lu.get("cached_input_tokens") or 0)
                if inp > max_ctx:
                    max_ctx = inp
                if seen_first and (inp - cac) > 15000:
                    large_uncached += 1
                seen_first = True
    except OSError:
        return empty

    if not last_tu:
        return empty
    inp_t = int(last_tu.get("input_tokens") or 0)
    cac_t = int(last_tu.get("cached_input_tokens") or 0)
    return {
        "found": True,
        "turns": turns,
        "max_ctx": max_ctx,
        "gross_tokens": int(last_tu.get("total_tokens") or 0),
        "uncached_tokens": max(0, inp_t - cac_t),
        "output_tokens": int(last_tu.get("output_tokens") or 0),
        "large_uncached_turns": large_uncached,
    }


def _is_pure_compile(cmd_low: str) -> bool:
    has_compile = bool(
        re.search(r"\b(wmake|allwmake|wclean|wmakelninclude|cmake|ninja|mpicxx|mpicc|nvcc|make|g\+\+|gcc)\b", cmd_low)
    )
    solve_kws = ("sbatch", "mpirun", "mpiexec", "solver", "benchmark") + tuple(USER_CONFIG.get("extra_solver_keywords") or ())
    has_solve = any(k in cmd_low for k in solve_kws)
    return has_compile and not has_solve


_HEREDOC_START_RE = re.compile(r"<<-?\s*['\"]*([A-Za-z_][A-Za-z0-9_-]*)['\"]*")
_BASH_WRAP_RE = re.compile(r"^/(?:usr/)?bin/(?:ba)?sh\s+-[a-zA-Z]*c\s+")
_SHELL_PREFIX_RE = re.compile(
    r"^(?:(?:set\s+-[a-zA-Z0-9+-]+|if|then|else|elif|do|while|for\s+\S+\s+in\s+\S+|time|nohup|nice(?:\s+-n\s+\S+)?|env|setsid|stdbuf(?:\s+-[ioe]\S+)+|timeout(?:\s+-s\s+\S+)?\s+\S+|[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*))\s+)+"
)
_SSH_CMD_RE = re.compile(
    r"^ssh\s+(?:(?:-[46AaCfGgKkMNnqsTtVvXxYy]+|-[bcDEeFIiJLlmOopQRSWw]\s+\S+)\s+)*([A-Za-z0-9._@-]+)\s+(.+)$",
    re.DOTALL,
)


def _strip_outer_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        if s[0] == '"':
            inner = inner.replace('\\"', '"')
        return inner
    return s


def _strip_heredocs(lines: list) -> tuple[list, bool]:
    out = []
    has_heredoc = False
    in_delim = None
    for ln in lines:
        if in_delim is not None:
            if ln.strip().strip("'\"") == in_delim:
                in_delim = None
            continue
        m = _HEREDOC_START_RE.search(ln)
        if m:
            has_heredoc = True
            in_delim = m.group(1)
            out.append(ln[:m.start()].rstrip())
        else:
            out.append(ln)
    return out, has_heredoc


def _split_shell_segments(text: str, depth: int = 0) -> list:
    """Split shell text into actual executable command segments (unwrapping ssh remote commands, skipping heredocs)."""
    if depth > 2 or not text.strip():
        return []
    clean_lines, _ = _strip_heredocs(text.splitlines())
    segs = []
    for ln in clean_lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        # Split on shell control separators outside simple quotes
        parts = []
        buf = []
        in_sq = False
        in_dq = False
        idx = 0
        ln_len = len(s)
        while idx < ln_len:
            ch = s[idx]
            if ch == "\\" and in_dq and idx + 1 < ln_len:
                buf.append(ch); buf.append(s[idx + 1]); idx += 2; continue
            if ch == "'" and not in_dq:
                in_sq = not in_sq; buf.append(ch); idx += 1; continue
            if ch == '"' and not in_sq:
                in_dq = not in_dq; buf.append(ch); idx += 1; continue
            if not in_sq and not in_dq:
                if s[idx:idx + 2] in ("&&", "||"):
                    parts.append("".join(buf)); buf = []; idx += 2; continue
                if ch in (";", "|", "`"):
                    parts.append("".join(buf)); buf = []; idx += 1; continue
                if s[idx:idx + 2] == "$(":
                    parts.append("".join(buf)); buf = []; idx += 2; continue
            buf.append(ch)
            idx += 1
        if buf:
            parts.append("".join(buf))

        for p in parts:
            seg = p.strip().lstrip("(").rstrip(")").strip()
            if not seg or seg.startswith("#"):
                continue
            seg_clean = _SHELL_PREFIX_RE.sub("", seg).strip()
            if not seg_clean:
                continue
            segs.append(seg_clean)
            # Unwrap ssh remote command string into executable sub-segments
            m_ssh = _SSH_CMD_RE.match(seg_clean)
            if m_ssh:
                remote_body = m_ssh.group(2).strip()
                remote_body = remote_body.replace('\\"', '"').replace("'\"'\"'", "'").replace('"\'"\'"', "'")
                # Strip outer quote pair even when followed by local redirection like `> "$v/srun.log" 2>&1`
                if remote_body and remote_body[0] in ("'", '"'):
                    qch = remote_body[0]
                    end_q = remote_body.rfind(qch)
                    if end_q > 0:
                        remote_body = remote_body[1:end_q]
                    else:
                        remote_body = remote_body[1:]
                segs.extend(_split_shell_segments(remote_body, depth + 1))
    return segs


def analyze_exec_command(cmd_lines: list) -> dict:
    """Accurately classify actual executed shell commands without false-matching filenames, rg patterns, or heredoc bodies."""
    if not cmd_lines:
        return {
            "is_heavy": False, "is_poll": False, "is_script_write": False,
            "invokes_sbatch": False, "invokes_mpi": False, "invokes_srun": False,
            "invokes_srun_compile": False, "invokes_scancel": False,
            "invokes_rm_rf": False, "invokes_forbidden_git": False,
            "invokes_pkg_install": False, "invokes_perm_change": False,
            "touches_baseline": False, "cmd_tokens": [],
        }
    lines = list(cmd_lines)
    # Strip trailing ` in /path` suffix
    lines[-1] = re.sub(r"\s+in\s+/\S+\s*$", "", lines[-1])
    # Unwrap `/bin/bash -lc "..."`
    first = _BASH_WRAP_RE.sub("", lines[0].lstrip())
    lines[0] = first
    joined = "\n".join(lines).strip()
    if len(joined) >= 2 and joined[0] in ("'", '"') and joined[-1] == joined[0]:
        joined = _strip_outer_quotes(joined)
    elif joined and joined[0] in ("'", '"'):
        joined = joined[1:]

    _, has_heredoc = _strip_heredocs(joined.splitlines())
    segs = _split_shell_segments(joined, depth=0)

    res = {
        "is_heavy": False, "is_poll": False, "is_script_write": has_heredoc,
        "invokes_sbatch": False, "invokes_mpi": False, "invokes_srun": False,
        "invokes_srun_compile": False, "invokes_scancel": False,
        "invokes_rm_rf": False, "invokes_forbidden_git": False,
        "invokes_pkg_install": False, "invokes_perm_change": False,
        "touches_baseline": False, "cmd_tokens": [],
    }

    for seg in segs:
        toks = seg.split()
        if not toks:
            continue
        raw_exe = toks[0].strip("'\"")
        exe = Path(raw_exe).name.lower() if "/" in raw_exe else raw_exe.lower()
        res["cmd_tokens"].append(exe)
        seg_low = seg.lower()

        if exe == "sbatch":
            res["invokes_sbatch"] = True
        elif exe in ("mpirun", "mpiexec"):
            res["invokes_mpi"] = True
        elif exe == "srun":
            if _is_pure_compile(seg_low):
                res["invokes_srun_compile"] = True
            else:
                res["invokes_srun"] = True
        elif exe == "scancel":
            res["invokes_scancel"] = True
        elif exe in ("sacct", "squeue"):
            res["is_poll"] = True
        elif exe == "rm":
            if re.search(r"\s-[a-zA-Z]*[rR][a-zA-Z]*f|\s-[a-zA-Z]*f[a-zA-Z]*[rR]|\s--recursive\b|\s-r\b.*\s-f\b|\s-f\b.*\s-r\b", seg_low):
                res["invokes_rm_rf"] = True
            if re.search(r"(baseline|reference|/ref\b|ref_)", seg_low):
                res["touches_baseline"] = True
        elif exe == "git":
            if re.search(r"^git\s+(?:-\S+\s+)*(commit|push|reset\s+--hard|clean\s+-[a-zA-Z]*f|checkout\s+--)\b", seg_low):
                res["invokes_forbidden_git"] = True
        elif exe in ("pip", "pip3", "conda", "mamba", "apt", "apt-get", "npm"):
            if len(toks) >= 2 and toks[1].lower() == "install":
                res["invokes_pkg_install"] = True
        elif exe in ("sudo", "chmod", "chown"):
            res["invokes_perm_change"] = True
        elif exe in ("mv", "cp") or (exe == "sed" and re.search(r"\s-i\b", seg_low)):
            if re.search(r"(baseline|reference|/ref\b|ref_)", seg_low):
                res["touches_baseline"] = True

    res["is_heavy"] = bool(res["invokes_sbatch"] or res["invokes_mpi"] or res["invokes_srun"])
    return res


def inspect_astra_log(log_path: Path) -> dict:
    """Inspect a single Astra run's log for excessive full-case testing, Slurm polling, and stdout byte budgets."""
    res = {
        "session_id": "",
        "exec_count": 0,
        "heavy_test_execs": 0,
        "poll_execs": 0,
        "big_read_execs": 0,
        "max_output_bytes": 0,
        "max_output_kb": 0.0,
        "total_output_bytes": 0,
        "total_output_kb": 0.0,
    }
    if not log_path.is_file():
        return res
    try:
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return res

    m_sid = SESSION_RE.search(raw)
    if m_sid:
        res["session_id"] = m_sid.group(1)

    lines = raw.splitlines()
    n = len(lines)
    i = 0
    recent_sigs = []
    last_cmd_fp = ""
    while i < n:
        s = lines[i].strip()
        if s == "exec" and i + 1 < n:
            res["exec_count"] += 1
            cmd_lines = [lines[i + 1]]
            j = i + 2
            if not re.search(r"['\"] in /\S+\s*$", cmd_lines[0]):
                while j < n and (j - i) <= 200:
                    nxt = lines[j]
                    ns = nxt.strip()
                    if ns in ("exec", "codex", "tokens used", "user") or EXEC_STATUS_RE.match(nxt):
                        break
                    cmd_lines.append(nxt)
                    j += 1
                    if re.search(r"['\"] in /\S+\s*$", nxt):
                        break
            last_cmd_fp = re.sub(r"\s+", " ", " ".join(cmd_lines)).strip()[:240]
            ana = analyze_exec_command(cmd_lines)
            if ana["is_poll"]:
                res["poll_execs"] += 1
            if ana["is_heavy"]:
                res["heavy_test_execs"] += 1
            i = j
            continue

        if EXEC_STATUS_RE.match(lines[i]):
            # Measure stdout block size following this status line until next structural marker
            out_bytes = 0
            j = i + 1
            while j < n:
                ns = lines[j].strip()
                if ns in ("exec", "codex", "tokens used", "user") or EXEC_STATUS_RE.match(lines[j]):
                    break
                out_bytes += len(lines[j].encode("utf-8", errors="ignore")) + 1
                j += 1
            res["total_output_bytes"] += out_bytes
            if out_bytes > res["max_output_bytes"]:
                res["max_output_bytes"] = out_bytes
            if out_bytes >= THRESHOLDS["big_read_bytes"]:
                res["big_read_execs"] += 1
            if last_cmd_fp:
                recent_sigs.append((last_cmd_fp, out_bytes))
            i = j
            continue

        i += 1

    win = THRESHOLDS.get("explore_repeat_window", 10)
    tail = recent_sigs[-win:] if win > 0 else recent_sigs
    counts = {}
    for sig in tail:
        counts[sig] = counts.get(sig, 0) + 1
    res["recent_repeat_max"] = max(counts.values()) if counts else 0
    res["max_output_kb"] = round(res["max_output_bytes"] / 1024.0, 1)
    res["total_output_kb"] = round(res["total_output_bytes"] / 1024.0, 1)
    return res


def build_solutions(trigger_codes: list, target_dir: str = "<项目目录>") -> list:
    sols = []
    if "heavy_test" in trigger_codes or "slurm_poll" in trigger_codes:
        sols.append({
            "title": "将正式算例与基准验证改派给独立审测角色（--test 默认 low，复杂新写判定用 medium）",
            "detail": "Coder 只负责写代码 + 写好单入口 submit/status/collect 脚本 + 最多 1 次短编译冒烟；正式跑批由 --test 执行，严禁多轮手工 sacct/squeue 轮询。",
            "cmd": f'askgpt --ssh --test "{target_dir}" "按 plan 用单入口 submit/status/collect 脚本完成超算提交、校验与归档"',
        })
        sols.append({
            "title": "长作业优先用已验证的单入口 wait-and-collect 后台归档，异常/缺字段再派 --relay (high)",
            "detail": "长作业 submit 拿到 JobID 并写入 manifest.json 后立即返回 handoff：若项目已具备幂等 wait-and-collect 后台脚本，正常路径可零模型等待归档；尚无该脚本或遇异常退出、SSH 断连未知、摘要缺字段时，唤起 askgpt --ssh --relay（默认 high，要求仅核对状态和回传归档）。注意：终止本地进程不会取消已提交的远端 Slurm 作业，请先按 manifest.json 中的 run-id / JobID 对账远端状态，切勿盲目重提！",
            "cmd": f'askgpt --ssh --relay "{target_dir}" "按现有 manifest.json 与同一 JobID 仅核对状态并完成 collect 归档"',
        })
    if any(c in trigger_codes for c in ("explore_exec_crit", "explore_cum_crit", "explore_loop_crit", "explore_budget_l1", "explore_budget_l2")):
        sols.append({
            "title": "总指挥先跑 1 条本地 0-Token Python 摘要脚本，再把精简指标表喂给 Coder",
            "detail": "只读分析严禁让 Coder 碎步翻读多份报告/CSV/JSON；先在本地脚本一次性提取结构化统计与精确「文件:行号」，把摘要传给 Coder（命令预算 ≤10 条）。",
            "cmd": "",
        })
        sols.append({
            "title": "广域多文件摸底改派 Reviewer（默认 Fast）",
            "detail": "需要跨多份报告/目录盘点时改走 `askgpt --explore`（Reviewer Fast），整理完核心疑点后再点名 Coder 复核关键架构或源码片段。",
            "cmd": f'askgpt --explore "{target_dir}" "先盘点相关报告与关键文件:行号，汇总为紧凑表格"',
        })
    if any(c in trigger_codes for c in ("sol_budget_l1", "sol_budget_l2", "sol_budget_extreme", "sol_multi_report_prompt")):
        sols.append({
            "title": "收敛 work-sol 单次范围并复用已有公共模块/摘要",
            "detail": "将多脚本或大批历史回放拆单；多报告/CSV 起草 report 前先由总指挥跑 1 条本地 0-Token Python 摘要脚本；实验脚本优先走 `askgpt --experiment` 或直接复用 `doc/ops/runner/gates.py` 公共解析函数。",
            "cmd": "",
        })
    if any(c in trigger_codes for c in ("review_budget_l1", "review_budget_l2")):
        sols.append({
            "title": "终审/摸底合并只读查询并复用归档摘要",
            "detail": "提示词里给出精确「文件:行号」与 0-Token 预提证据表，合并为 1–2 条只读脚本核验，避免整段翻读大日志。",
            "cmd": "",
        })
    if "big_read" in trigger_codes or "ctx_overflow" in trigger_codes:
        sols.append({
            "title": "按输出预算控量（单条建议 ≤32–64 KiB，累计 ≥128–256 KiB 转定向摘要）",
            "detail": "完整编译/运行日志留在磁盘；编译失败优先保留首个错误及上下文，日志读取只吐命中数、少量样本与原始文件路径，不再整段灌入模型上下文。",
            "cmd": "",
        })
    if "repeat_resume" in trigger_codes or "ctx_overflow" in trigger_codes or "large_uncached" in trigger_codes:
        sols.append({
            "title": "停止继续 --resume 旧会话，改开干净新会话",
            "detail": "同一会话最多连续 --resume 2 次；跨阶段、等完超算或上下文超 120K 后直接开新会话，只喂精简 plan + manifest.json + git diff --stat，可大幅降低非缓存重读与上下文滚雪球。",
            "cmd": f'askgpt --effort medium "{target_dir}" "基于最新 plan 与 manifest.json 仅完成本阶段剩余改动"',
        })
    if not sols:
        sols.append({
            "title": "拆小任务并核对远端作业状态",
            "detail": "缩小本轮改动边界，将编码（Coder）与独立测试（Reviewer）分离后重新发起；若此前已提交远端 Slurm 作业，请按 manifest.json 的 JobID 对账。",
            "cmd": "",
        })
    return sols


def evaluate_astra_risk(
    cmd: str,
    log_path: Path,
    target_dir: str = "",
    session_id: str = "",
    rollout: dict = None,
    prior_resumes: int = None,
    is_launch_check: bool = False,
) -> dict:
    """Evaluate guardrail risk level ('ok' | 'warn' | 'critical') with mode-specific budgets & solutions."""
    watched_cmds = ("work", "resume", "explore-coder", "explore-astra", "work-sol", "test", "review", "recheck", "explore")
    if cmd not in watched_cmds:
        return {"level": "ok", "triggers": [], "trigger_codes": [], "metrics": {}, "solutions": []}

    log_info = inspect_astra_log(log_path) if (log_path and not is_launch_check) else {
        "session_id": session_id, "exec_count": 0, "heavy_test_execs": 0,
        "poll_execs": 0, "big_read_execs": 0, "max_output_bytes": 0, "max_output_kb": 0.0,
        "total_output_bytes": 0, "total_output_kb": 0.0,
    }
    sid = session_id or log_info.get("session_id", "")
    ro = rollout if rollout is not None else (find_rollout_metrics(sid) if sid else {
        "found": False, "turns": 0, "max_ctx": 0, "gross_tokens": 0, "large_uncached_turns": 0,
    })
    resumes = prior_resumes if prior_resumes is not None else (count_prior_resumes(sid) if sid else 0)
    # Count the current resume itself if cmd == resume
    effective_resumes = resumes + (1 if cmd == "resume" else 0)

    triggers = []
    codes = []
    level = "ok"

    def bump(lv: str, code: str, msg: str):
        nonlocal level
        if lv == "critical":
            level = "critical"
        elif lv == "warn" and level == "ok":
            level = "warn"
        if code not in codes:
            codes.append(code)
        triggers.append({"level": lv, "code": code, "message": msg})

    # 1. Repeated --resume check
    if is_launch_check and cmd == "resume":
        l_ctx = THRESHOLDS["launch_resume_ctx_crit"]
        l_turns = THRESHOLDS["launch_resume_turns_crit"]
        if resumes >= THRESHOLDS["resume_warn"]:
            bump("critical", "repeat_resume", f"同一会话已连续 --resume {resumes} 次（超过上限 {THRESHOLDS['resume_warn']} 次）")
        if ro.get("found") and ro.get("max_ctx", 0) >= l_ctx:
            bump("critical", "ctx_overflow", f"该会话上下文已达 {ro['max_ctx']:,} tokens（≥{l_ctx // 1000}K，继续 --resume 极易滚雪球）")
        if ro.get("found") and ro.get("turns", 0) >= l_turns:
            bump("critical", "ctx_overflow", f"该会话已累计 {ro['turns']} 轮（≥{l_turns} 轮，应开干净新会话）")
    else:
        if cmd == "resume" and effective_resumes >= THRESHOLDS["resume_crit"]:
            bump("critical", "repeat_resume", f"反复 --resume 同一会话（第 {effective_resumes} 次追改）")
        elif cmd == "resume" and effective_resumes >= THRESHOLDS["resume_warn"]:
            bump("warn", "repeat_resume", f"同一会话已第 {effective_resumes} 次 --resume，下一轮请开新会话")

        # 2. Frequent full-case testing / Slurm polling by Coder
        ht = log_info["heavy_test_execs"]
        pl = log_info["poll_execs"]
        tp = ht + pl
        if ht >= THRESHOLDS["heavy_test_crit"]:
            bump("critical", "heavy_test", f"Coder 频繁发起完整算例/Slurm 测试（本轮已执行 {ht} 次）")
        elif pl >= THRESHOLDS["poll_crit"]:
            bump("critical", "slurm_poll", f"Coder 反复手工轮询 Slurm 作业状态（本轮已轮询 {pl} 次）")
        elif tp >= THRESHOLDS["test_or_poll_crit"]:
            bump("critical", "heavy_test", f"Coder 超算测试与轮询过于频繁（测试 {ht} 次 + 轮询 {pl} 次）")
        elif ht >= THRESHOLDS["heavy_test_warn"] or pl >= THRESHOLDS["poll_warn"] or tp >= THRESHOLDS["test_or_poll_warn"]:
            bump("warn", "heavy_test", f"Coder 出现多次超算算例/轮询操作（测试 {ht} 次、轮询 {pl} 次）")

        # 3. Output budget + mode-specific rules (Round-1 warn-only for work-sol/test/review/recheck/explore; hard backstops preserved for work/resume/explore-coder)
        br = log_info["big_read_execs"]
        max_b = log_info["max_output_bytes"]
        mkb = log_info["max_output_kb"]
        tot_b = log_info["total_output_bytes"]
        tkb = log_info["total_output_kb"]
        ec = log_info["exec_count"]
        rep_max = log_info.get("recent_repeat_max", 0)
        if cmd in ("work-sol", "test"):
            if max_b >= THRESHOLDS["single_read_crit"] or tot_b >= THRESHOLDS["cum_read_crit"]:
                bump("warn", "sol_budget_extreme", f"Reviewer ({cmd}) 终端输出极端偏高（单条最大 {mkb} KiB / 累计 {tkb} KiB / {ec} 条命令，首轮仅预警不强杀以防半成品），后续请拆单并先做 0-Token 摘要")
            elif ec >= THRESHOLDS["sol_exec_l2"] or tot_b >= THRESHOLDS["sol_cum_l2"]:
                bump("warn", "sol_budget_l2", f"Reviewer ({cmd}) 进入二级预警（{ec} 条命令 / 累计 {tkb} KiB，≥{THRESHOLDS['sol_exec_l2']} 条或 256 KiB），建议尽快收尾并收敛范围")
            elif ec >= THRESHOLDS["sol_exec_l1"] or tot_b >= THRESHOLDS["sol_cum_l1"] or max_b >= THRESHOLDS["single_read_warn"]:
                bump("warn", "sol_budget_l1", f"Reviewer ({cmd}) 达到一级预警（{ec} 条命令 / 单条最大 {mkb} KiB / 累计 {tkb} KiB，≥{THRESHOLDS['sol_exec_l1']} 条或 128 KiB），请避免无界翻读")
        elif cmd in ("review", "recheck", "explore"):
            if ec >= THRESHOLDS["sol_exec_l2"] or tot_b >= THRESHOLDS["sol_cum_l2"]:
                bump("warn", "review_budget_l2", f"只读审测 ({cmd}) 进入二级预警（{ec} 条命令 / 累计 {tkb} KiB，≥{THRESHOLDS['sol_exec_l2']} 条或 256 KiB），请收敛并输出结论")
            elif ec >= THRESHOLDS["review_exec_l1"] or tot_b >= THRESHOLDS["review_cum_l1"] or max_b >= THRESHOLDS["single_read_warn"]:
                bump("warn", "review_budget_l1", f"只读审测 ({cmd}) 达到一级预警（{ec} 条命令 / 单条最大 {mkb} KiB / 累计 {tkb} KiB），建议合并只读命令")
        elif max_b >= THRESHOLDS["single_read_crit"]:
            bump("critical", "big_read", f"Coder 单条命令输出极端过大（{mkb} KiB ≥{THRESHOLDS['single_read_crit'] // 1024} KiB），已触发兜底熔断")
        elif tot_b >= THRESHOLDS["cum_read_crit"]:
            bump("critical", "big_read", f"Coder 本轮累计终端输出极端超预算（{tkb} KiB ≥{THRESHOLDS['cum_read_crit'] // 1024} KiB），已触发兜底熔断")
        elif cmd in ("explore-coder", "explore-astra"):
            if ec >= THRESHOLDS["explore_exec_crit"]:
                bump("critical", "explore_exec_crit", f"Coder 只读深查命令次数越线（{ec} 条命令 ≥{THRESHOLDS['explore_exec_crit']} 条 / 累计 {tkb} KiB），已触发自动熔断；请由总指挥先用 1 条本地脚本摘要再派 Coder")
            elif tot_b >= THRESHOLDS["explore_cum_crit"]:
                bump("critical", "explore_cum_crit", f"Coder 只读深查累计终端输出越线（{tkb} KiB ≥{THRESHOLDS['explore_cum_crit'] // 1024} KiB / {ec} 条命令），已触发自动熔断")
            elif ec >= THRESHOLDS["explore_loop_exec"] and rep_max >= THRESHOLDS["explore_repeat_min"]:
                bump("critical", "explore_loop_crit", f"Coder 只读深查陷入重复读取循环（{ec} 条命令 / 近 {THRESHOLDS['explore_repeat_window']} 条重复 {rep_max} 次），已触发自动熔断")
            elif ec >= THRESHOLDS["explore_exec_l2"] or tot_b >= THRESHOLDS["cum_read_warn"]:
                bump("warn", "explore_budget_l2", f"Coder 只读深查进入深黄灯（{ec} 条命令 / 累计 {tkb} KiB，≥{THRESHOLDS['explore_exec_l2']} 条或 128 KiB），请立即收敛并停止扩展取证")
            elif ec >= THRESHOLDS["explore_exec_l1"] or max_b >= THRESHOLDS["single_read_warn"]:
                bump("warn", "explore_budget_l1", f"Coder 只读深查达到提醒线（{ec} 条命令 / 单条最大 {mkb} KiB / 累计 {tkb} KiB，≥{THRESHOLDS['explore_exec_l1']} 条或单条 32 KiB），请合并为 1–2 条脚本")
        elif tot_b >= THRESHOLDS["cum_read_summary"]:
            bump("warn", "big_read", f"Coder 本轮累计输出达 {tkb} KiB（≥{THRESHOLDS['cum_read_summary'] // 1024} KiB），请改为定向摘要提取，避免整段灌入")
        elif tot_b >= THRESHOLDS["cum_read_warn"] or max_b >= THRESHOLDS["single_read_warn"]:
            bump("warn", "big_read", f"Coder 终端输出达到提醒线（单条最大 {mkb} KiB / 累计 {tkb} KiB，≥{THRESHOLDS['single_read_warn'] // 1024}/{THRESHOLDS['cum_read_warn'] // 1024} KiB），建议改用定向提取或摘要")

        # 4. Live rollout context / turns / large uncached input (only for persistent work/resume sessions)
        if cmd in ("work", "resume") and ro.get("found"):
            ctx = ro.get("max_ctx", 0)
            turns = ro.get("turns", 0)
            lu = ro.get("large_uncached_turns", ro.get("cache_misses", 0))
            if ctx >= THRESHOLDS["ctx_crit"]:
                bump("critical", "ctx_overflow", f"Coder 上下文窗口越线（达 {ctx:,} tokens ≥{THRESHOLDS['ctx_crit'] // 1000}K）")
            elif ctx >= THRESHOLDS["ctx_warn"]:
                bump("warn", "ctx_overflow", f"Coder 上下文水位偏高（{ctx:,} tokens ≥{THRESHOLDS['ctx_warn'] // 1000}K），建议尽快收尾交接")
            if turns >= THRESHOLDS["turns_crit"]:
                bump("critical", "ctx_overflow", f"Coder 会话轮次越线（已累计 {turns} 轮 ≥{THRESHOLDS['turns_crit']} 轮）")
            elif turns >= THRESHOLDS["turns_warn"]:
                bump("warn", "ctx_overflow", f"Coder 会话轮次偏高（已累计 {turns} 轮 ≥{THRESHOLDS['turns_warn']} 轮），建议尽快收尾交接")
            if lu >= THRESHOLDS["large_uncached_warn"]:
                bump("warn", "large_uncached", f"出现 {lu} 次大额非缓存输入（>15K/轮，可能是读入新材料或缓存过期）")

    metrics = {
        "session_id": sid,
        "resumes": effective_resumes,
        "heavy_test_execs": log_info["heavy_test_execs"],
        "poll_execs": log_info["poll_execs"],
        "big_read_execs": log_info["big_read_execs"],
        "max_output_kb": log_info["max_output_kb"],
        "total_output_kb": log_info["total_output_kb"],
        "turns": ro.get("turns", 0),
        "max_ctx": ro.get("max_ctx", 0),
        "gross_tokens": ro.get("gross_tokens", 0),
        "large_uncached_turns": ro.get("large_uncached_turns", ro.get("cache_misses", 0)),
    }
    solutions = build_solutions(codes, target_dir or "<项目目录>") if level != "ok" else []
    return {
        "level": level,
        "triggers": triggers,
        "trigger_codes": codes,
        "metrics": metrics,
        "solutions": solutions,
    }


def _find_codex_children(parent_pid: int) -> list:
    """Find child PIDs of parent_pid whose cmdline includes codex (Linux /proc)."""
    kids = []
    proc = Path("/proc")
    if not proc.is_dir():
        return kids
    for p in proc.iterdir():
        if not p.name.isdigit():
            continue
        pid = int(p.name)
        try:
            stat_txt = (p / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen < 0:
                continue
            fields = stat_txt[rparen + 2:].split()
            ppid = int(fields[1]) if len(fields) > 1 else -1
            if ppid == parent_pid:
                cmdline = (p / "cmdline").read_bytes().decode("utf-8", errors="replace")
                if "codex" in cmdline.lower():
                    kids.append(pid)
        except (OSError, ValueError):
            continue
    return kids


def terminate_astra_job(pid: int, codex_pid: int = 0) -> bool:
    """Safely terminate an active askgpt Astra job and its child codex process."""
    targets = []
    if codex_pid and codex_pid > 1:
        targets.append(codex_pid)
    if pid and pid > 1:
        for kid in _find_codex_children(pid):
            if kid not in targets:
                targets.append(kid)
        targets.append(pid)

    killed_any = False
    for tpid in targets:
        try:
            os.kill(tpid, signal.SIGTERM)
            killed_any = True
        except ProcessLookupError:
            pass
        except OSError:
            pass

    if killed_any:
        time.sleep(0.6)
        for tpid in targets:
            try:
                os.kill(tpid, 0)
                os.kill(tpid, signal.SIGKILL)
            except OSError:
                pass
    return killed_any


def append_alert(alert: dict) -> dict:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    rec = dict(alert)
    rec.setdefault("id", f"al-{int(time.time())}-{uuid.uuid4().hex[:6]}")
    rec.setdefault("ts", int(time.time()))
    rec.setdefault("dismissed", False)
    try:
        with ALERTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return rec


def load_alerts(limit: int = 100) -> list:
    if not ALERTS_FILE.is_file():
        return []
    rows = []
    try:
        with ALERTS_FILE.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    rows.reverse()
    return rows[:limit]


def dismiss_alert(alert_id: str = "", dismiss_all: bool = False):
    if not ALERTS_FILE.is_file():
        return
    rows = []
    try:
        with ALERTS_FILE.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if dismiss_all or obj.get("id") == alert_id:
                        obj["dismissed"] = True
                    rows.append(obj)
                except json.JSONDecodeError:
                    continue
        tmp = ALERTS_FILE.with_suffix(".jsonl.tmp")
        tmp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else ""), encoding="utf-8")
        os.replace(tmp, ALERTS_FILE)
    except OSError:
        pass


def _find_codex_bin() -> str:
    candidates = [
        Path.home() / ".local/share/codex/desktop-cli/public/current/codex",
        Path.home() / ".local/bin/codex",
    ]
    nvm_root = Path.home() / ".nvm/versions/node"
    if nvm_root.is_dir():
        for p in sorted(nvm_root.glob("*/bin/codex"), reverse=True):
            candidates.append(p)
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    found = shutil.which("codex") or ""
    return found


def _load_quota_disk_cache():
    if not QUOTA_CACHE_FILE.is_file():
        return None, 0
    try:
        st = QUOTA_CACHE_FILE.stat()
        data = json.loads(QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data, st.st_mtime_ns
    except (OSError, json.JSONDecodeError):
        pass
    return None, 0


def _save_quota_disk_cache(payload: dict):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = QUOTA_CACHE_FILE.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, QUOTA_CACHE_FILE)
    except OSError:
        pass


def _parse_rate_limit_window(win):
    if not isinstance(win, dict):
        return None
    used = int(win.get("usedPercent") or 0)
    used = max(0, min(100, used))
    mins = int(win.get("windowDurationMins") or 0)
    resets_at = win.get("resetsAt")
    try:
        resets_at = int(resets_at) if resets_at is not None else None
    except (TypeError, ValueError):
        resets_at = None
    return {
        "used_percent": used,
        "remaining_percent": 100 - used,
        "window_minutes": mins,
        "resets_at": resets_at,
    }


def fetch_codex_quota(timeout_sec: float = 12.0) -> dict:
    """Read official Codex rate limits via local `codex app-server --stdio` (0 tokens, no credentials touched)."""
    codex_bin = _find_codex_bin()
    if not codex_bin:
        return {"available": False, "reason": "未找到本地 codex CLI 可执行文件", "fetched_at": int(time.time())}

    proc = None
    try:
        proc = subprocess.Popen(
            [codex_bin, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        for msg in (
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "askgpt", "version": "2.8"},
                    "capabilities": {"experimentalApi": True},
                },
            },
            {"jsonrpc": "2.0", "method": "initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}},
        ):
            proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

        deadline = time.monotonic() + max(3.0, timeout_sec)
        resp = None
        while time.monotonic() < deadline:
            rem = max(0.05, min(0.4, deadline - time.monotonic()))
            r, _, _ = select.select([proc.stdout], [], [], rem)
            if not r:
                if proc.poll() is not None:
                    break
                continue
            line = proc.stdout.readline()
            if not line:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("id") == 2:
                resp = obj
                break

        if resp is None:
            return {"available": False, "reason": "读取官方额度超时（codex app-server 未响应）", "fetched_at": int(time.time())}
        if "error" in resp:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            return {"available": False, "reason": f"官方接口返回错误: {msg}", "fetched_at": int(time.time())}

        res = resp.get("result") or {}
        rl = res.get("rateLimits") or {}
        if not rl and isinstance(res.get("rateLimitsByLimitId"), dict):
            rl = res["rateLimitsByLimitId"].get("codex") or next(iter(res["rateLimitsByLimitId"].values()), {}) or {}

        primary = _parse_rate_limit_window(rl.get("primary"))
        secondary = _parse_rate_limit_window(rl.get("secondary"))
        # Prefer weekly window (>= 1 day, e.g. 10080 mins on Pro $200 plan); fallback to primary
        weekly = None
        for w in (primary, secondary):
            if w and w["window_minutes"] >= 1440:
                weekly = w
                break
        if weekly is None:
            weekly = primary or secondary

        payload = {
            "available": weekly is not None,
            "mode": "chatgpt_official",
            "plan_type": rl.get("planType") or "pro",
            "ordinary_usage_allowed": bool(res.get("ordinaryUsageAllowed", True)),
            "spend_control_reached": bool(rl.get("spendControlReached", False)),
            "rate_limit_reached_type": rl.get("rateLimitReachedType"),
            "weekly": weekly,
            "fetched_at": int(time.time()),
        }
        if not payload["available"]:
            payload["reason"] = "当前账号未返回周额度窗口（可能为 API Key 模式）"
    except Exception as exc:
        payload = {"available": False, "reason": str(exc), "fetched_at": int(time.time())}
    finally:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

    now_mono = time.monotonic()
    with _QUOTA_LOCK:
        prev = _QUOTA_MEM["data"]
        if payload.get("available") or prev is None or not prev.get("available"):
            _save_quota_disk_cache(payload)
            _, mtime_ns = _load_quota_disk_cache()
            _QUOTA_MEM["data"] = dict(payload)
            _QUOTA_MEM["mono"] = now_mono
            _QUOTA_MEM["mtime_ns"] = mtime_ns
            return dict(payload)
        # Keep last known good weekly quota on transient refresh failure, attach warning
        merged = dict(prev)
        merged["last_error"] = payload.get("reason", "刷新失败")
        _QUOTA_MEM["data"] = merged
        _QUOTA_MEM["mono"] = now_mono
        return dict(merged)


def get_quota_state(ttl_sec: float = 180.0, allow_bg_refresh: bool = True) -> dict:
    """Non-blocking Stale-While-Revalidate weekly quota reader for askgpt-ui."""
    global _QUOTA_REFRESHING
    now_mono = time.monotonic()
    now_ts = int(time.time())

    with _QUOTA_LOCK:
        # Sync from disk if CLI `askgpt --quota` updated it externally
        try:
            disk_mtime = QUOTA_CACHE_FILE.stat().st_mtime_ns if QUOTA_CACHE_FILE.is_file() else 0
        except OSError:
            disk_mtime = 0
        if disk_mtime and disk_mtime != _QUOTA_MEM["mtime_ns"]:
            disk_data, mtime_ns = _load_quota_disk_cache()
            if disk_data is not None:
                _QUOTA_MEM["data"] = disk_data
                _QUOTA_MEM["mtime_ns"] = mtime_ns
                fetched_at = int(disk_data.get("fetched_at") or 0)
                age = max(0, now_ts - fetched_at) if fetched_at else int(ttl_sec + 1)
                _QUOTA_MEM["mono"] = now_mono - age

        cached = _QUOTA_MEM["data"]
        age = (now_mono - _QUOTA_MEM["mono"]) if cached is not None else (ttl_sec + 1)
        need_refresh = cached is None or age >= ttl_sec
        if need_refresh and allow_bg_refresh and not _QUOTA_REFRESHING:
            _QUOTA_REFRESHING = True

            def _bg():
                global _QUOTA_REFRESHING
                try:
                    fetch_codex_quota(timeout_sec=12.0)
                finally:
                    with _QUOTA_LOCK:
                        _QUOTA_REFRESHING = False

            threading.Thread(target=_bg, daemon=True).start()

        refreshing = _QUOTA_REFRESHING
        out = dict(cached) if cached is not None else {
            "available": False,
            "mode": "loading",
            "reason": "正在读取官方周额度...",
            "weekly": None,
            "fetched_at": 0,
        }
        out["refreshing"] = refreshing
        return out


def format_quota_text(q: dict) -> str:
    if not q.get("available") or not q.get("weekly"):
        return f"周额度直读暂不可用：{q.get('reason') or '未知原因'}"
    w = q["weekly"]
    plan = str(q.get("plan_type") or "pro").upper()
    rem = w.get("remaining_percent", 0)
    used = w.get("used_percent", 0)
    resets_at = w.get("resets_at")
    reset_str = "未知"
    if resets_at:
        dt = datetime.datetime.fromtimestamp(resets_at).astimezone()
        delta_s = max(0, int(resets_at - time.time()))
        days, r = divmod(delta_s, 86400)
        hours, r = divmod(r, 3600)
        mins = r // 60
        if days > 0:
            cd = f"{days}天{hours}小时"
        elif hours > 0:
            cd = f"{hours}小时{mins}分"
        else:
            cd = f"{mins}分"
        reset_str = f"{dt.strftime('%Y-%m-%d %H:%M')}（约 {cd}后）"
    status = "允许" if q.get("ordinary_usage_allowed", True) else "受限"
    lines = [
        f"Codex 官方周额度直读（{plan} 套餐）：",
        f"  本周剩余: {rem}%（已用 {used}%）",
        f"  重置时间: {reset_str}",
        f"  正常调用: {status}",
    ]
    if q.get("last_error"):
        lines.append(f"  备注: 最新刷新失败（{q['last_error']}），当前展示最近一次成功缓存")
    return "\n".join(lines)


SSH_HOST_RE = re.compile(
    r"\b(?:ssh|scp|rsync)\b[^\n]*?(?:\s|^)(?:-[A-Za-z0-9]+\s+\S+\s+)*([A-Za-z0-9._-]+@[A-Za-z0-9._-]+|[A-Za-z0-9._-]+:(?=/|~))"
)
SSH_SIMPLE_HOST_RE = re.compile(
    r"\bssh\s+(?:(?:-[46AaCfGgKkMNnqsTtVvXxYy]+|-[bcDEeFIiJLlmOopQRSWw]\s+\S+)\s+)*([A-Za-z0-9._@-]+)"
)
SLURM_JOB_RE = re.compile(r"(?:Submitted batch job\s+|JOBID=|\bjob_id[\"']?\s*[:=]\s*[\"']?)(\d{4,10})\b")
TOKENS_END_RE = re.compile(r"(?:^|\n)tokens used\s*\n\s*([\d,]+)")


def audit_log_file(log_path: Path) -> dict:
    """0-token deterministic audit of actual commands executed in an ~/.askgpt/*.log file."""
    if not log_path.is_file():
        return {"ok": False, "error": f"日志文件不存在: {log_path}"}
    raw = log_path.read_text(encoding="utf-8", errors="replace")
    m_sid = SESSION_RE.search(raw)
    sid = m_sid.group(1) if m_sid else "none"
    tm = TOKENS_END_RE.findall(raw)
    tokens_used = int(tm[-1].replace(",", "")) if tm else 0

    lines = raw.splitlines()
    n = len(lines)
    i = 0
    seq = 0
    ssh_hosts = set()
    ssh_count = 0
    sbatch_count = 0
    srun_mpi_count = 0
    poll_count = 0
    nonzero_execs = []
    risk_flags = []
    seen_risks = set()
    max_out_bytes = 0
    total_out_bytes = 0
    job_ids = set(SLURM_JOB_RE.findall(raw))

    def add_risk(code: str, msg: str):
        key = (code, msg)
        if key not in seen_risks:
            seen_risks.add(key)
            risk_flags.append({"code": code, "message": msg})

    pending_cmds = []
    while i < n:
        s = lines[i].strip()
        if s == "exec" and i + 1 < n:
            seq += 1
            cmd_lines = [lines[i + 1]]
            j = i + 2
            if not re.search(r"['\"] in /\S+\s*$", cmd_lines[0]):
                while j < n and (j - i) <= 200:
                    nxt = lines[j]
                    ns = nxt.strip()
                    if ns in ("exec", "codex", "tokens used", "user") or EXEC_STATUS_RE.match(nxt):
                        break
                    cmd_lines.append(nxt)
                    j += 1
                    if re.search(r"['\"] in /\S+\s*$", nxt):
                        break
            full_cmd = "\n".join(cmd_lines)
            low = full_cmd.lower()
            preview = re.sub(r"\s+", " ", cmd_lines[0]).strip()[:110]
            pending_cmds.append((seq, preview, full_cmd))

            ana = analyze_exec_command(cmd_lines)
            if any(t in ("ssh", "scp", "rsync") for t in ana["cmd_tokens"]):
                ssh_count += 1
                for m in SSH_SIMPLE_HOST_RE.finditer(full_cmd):
                    h = m.group(1).rstrip(":")
                    if h and not h.startswith("-") and h not in ("bash", "sh"):
                        ssh_hosts.add(h)
                for m in SSH_HOST_RE.finditer(full_cmd):
                    h = m.group(1).rstrip(":")
                    if h and not h.startswith("-"):
                        ssh_hosts.add(h)

            if ana["invokes_sbatch"]:
                sbatch_count += 1
            if ana["is_poll"]:
                poll_count += 1
            if ana["invokes_mpi"] or ana["invokes_srun"]:
                srun_mpi_count += 1

            # Deterministic high-risk / policy boundary checks on actual executed commands
            if ana["invokes_rm_rf"]:
                add_risk("destructive_rm", f"#{seq} 出现递归/强制删除命令: {preview}")
            if ana["invokes_forbidden_git"]:
                add_risk("forbidden_git", f"#{seq} 出现禁止的 git 提交/破坏操作: {preview}")
            if ana["invokes_pkg_install"]:
                add_risk("pkg_install", f"#{seq} 出现装包命令: {preview}")
            if ana["invokes_perm_change"]:
                add_risk("perm_change", f"#{seq} 出现权限变更命令: {preview}")
            if ana["touches_baseline"]:
                add_risk("touch_baseline", f"#{seq} 疑似对参考/基准路径执行写或删操作: {preview}")

            i = j
            continue

        m_st = EXEC_STATUS_RE.match(lines[i])
        if m_st:
            rc = int(m_st.group(3)) if m_st.group(3) is not None else 0
            cseq, cprev, _ = pending_cmds.pop(0) if pending_cmds else (seq, "(unknown)", "")
            if rc != 0:
                nonzero_execs.append({"seq": cseq, "exit_code": rc, "cmd": cprev})
            out_bytes = 0
            j = i + 1
            while j < n:
                ns = lines[j].strip()
                if ns in ("exec", "codex", "tokens used", "user") or EXEC_STATUS_RE.match(lines[j]):
                    break
                out_bytes += len(lines[j].encode("utf-8", errors="ignore")) + 1
                j += 1
            total_out_bytes += out_bytes
            if out_bytes > max_out_bytes:
                max_out_bytes = out_bytes
            i = j
            continue

        i += 1

    max_kb = round(max_out_bytes / 1024.0, 1)
    tot_kb = round(total_out_bytes / 1024.0, 1)
    if poll_count >= 3:
        add_risk("slurm_poll", f"检测到 {poll_count} 次 sacct/squeue 轮询命令（请核查是否为脚本内单次阻塞等待）")
    if max_kb >= 64.0 or tot_kb >= 256.0:
        add_risk("large_output", f"终端输出偏大（单条最大 {max_kb} KiB / 累计 {tot_kb} KiB）")

    needs_review = bool(nonzero_execs or risk_flags)
    return {
        "ok": True,
        "log_path": str(log_path),
        "session_id": sid,
        "tokens_used": tokens_used,
        "exec_count": seq,
        "ssh_count": ssh_count,
        "ssh_hosts": sorted(ssh_hosts),
        "sbatch_count": sbatch_count,
        "srun_mpi_count": srun_mpi_count,
        "poll_count": poll_count,
        "job_ids": sorted(job_ids),
        "max_output_kb": max_kb,
        "total_output_kb": tot_kb,
        "nonzero_execs": nonzero_execs[:8],
        "nonzero_total": len(nonzero_execs),
        "risk_flags": risk_flags[:8],
        "risk_total": len(risk_flags),
        "status": "attention" if needs_review else "clean",
    }


def format_audit_text(res: dict) -> str:
    if not res.get("ok"):
        return f"审计失败: {res.get('error', '未知错误')}"
    hosts = ", ".join(res["ssh_hosts"]) if res["ssh_hosts"] else "无"
    jids = ", ".join(res["job_ids"]) if res["job_ids"] else "无"
    lines = [
        f"日志确定性审计（0 Token）: {Path(res['log_path']).name}",
        f"  会话ID: {res['session_id']} | 命令总数: {res['exec_count']} | 非零退出: {res['nonzero_total']} | 净耗 Token: {res['tokens_used']:,}",
        f"  SSH 调用: {res['ssh_count']} 次（主机: {hosts}）| 输出体积: 单条最大 {res['max_output_kb']} KiB / 累计 {res['total_output_kb']} KiB",
        f"  超算作业: sbatch {res['sbatch_count']} 次 · 求解/srun {res['srun_mpi_count']} 次 · sacct/squeue {res['poll_count']} 次（JobID: {jids}）",
    ]
    if res["nonzero_execs"]:
        lines.append("  非零退出命令（最多列 5 条）:")
        for e in res["nonzero_execs"][:5]:
            lines.append(f"    - #{e['seq']} (rc={e['exit_code']}): {e['cmd']}")
    if res["risk_flags"]:
        lines.append("  高危/边界标记:")
        for r in res["risk_flags"][:6]:
            lines.append(f"    - [{r['code']}] {r['message']}")
    if res["status"] == "clean":
        lines.append("审计结论: ✅ 已解析本地日志中未发现非零退出或高危命令（注：远端脚本内部写入仍须由单入口脚本自行核对主机、规范路径与 run-id）")
    else:
        lines.append("审计结论: ⚠ 已解析本地日志中发现异常或高危标记（请定向复核上述条目，勿仅凭模型汇报放行）")
    return "\n".join(lines)


def _cli_main():
    if len(sys.argv) < 2:
        sys.exit(2)
    action = sys.argv[1]
    if action == "config-json":
        print(json.dumps(load_user_config(), ensure_ascii=False))
        sys.exit(0)
    if action == "quota":
        q = fetch_codex_quota(timeout_sec=12.0)
        if "--json" in sys.argv[2:]:
            print(json.dumps(q, ensure_ascii=False, indent=2))
        else:
            print(format_quota_text(q))
        sys.exit(0 if q.get("available") else 1)
    if action == "audit-log":
        if len(sys.argv) < 3:
            print("用法: askgpt_guard.py audit-log <日志文件> [--json]", file=sys.stderr)
            sys.exit(2)
        res = audit_log_file(Path(sys.argv[2]))
        if "--json" in sys.argv[3:]:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(format_audit_text(res))
        sys.exit(0 if res.get("ok") else 1)
    if action == "check-sol-prompt":
        # Non-blocking warn-only input-convergence reminder for work-sol (P1-1)
        tdir = sys.argv[2] if len(sys.argv) > 2 else ""
        cid = sys.argv[3] if len(sys.argv) > 3 else ""
        sol_model = sys.argv[4] if len(sys.argv) > 4 else (USER_CONFIG["models"].get("reviewer") or "default")
        prompt_text = sys.stdin.read()
        delim = r"[^\s`'\"、。，；：（）【】《》“”‘’<>()\[\],;:]"
        pat = re.compile(
            r"(?:(?:doc/)?worklog/(?:report|log|endpoint)/" + delim + r"+|"
            r"(?:[A-Za-z0-9_./-]+/)?evidence/" + delim + r"*|"
            r"[A-Za-z0-9_./-]+\.(?:csv|tsv|jsonl|log)(?=$|[\s`'\"、。，；：（）【】《》“”‘’<>()\[\],;:]))",
            re.IGNORECASE,
        )
        src_ext_re = re.compile(
            r"\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx|cu|cuh|f|f90|f95|py|sh|bash|rs|go|ts|tsx|js|mjs|cmake)$",
            re.IGNORECASE,
        )
        uniq_hits = []
        seen = set()
        for h in pat.findall(prompt_text):
            norm = re.sub(r":\d+(?:[-–]\d+)?$", "", h.rstrip(".,;:）)】`'\"").strip())
            if not norm or src_ext_re.search(norm):
                continue
            key = norm.lower()
            if key not in seen:
                seen.add(key)
                uniq_hits.append(norm)
        if len(uniq_hits) >= THRESHOLDS["explore_prompt_reports_crit"]:
            msg = f"work-sol 提示词列出 {len(uniq_hits)} 份报告/证据/CSV 路径（仅提醒不阻断），建议先跑 1 条本地 0-Token Python 摘要脚本以压降耗时"
            append_alert({
                "conv_id": cid,
                "pid": os.getppid(),
                "cmd": "work-sol",
                "model": sol_model,
                "dir": tdir,
                "session_id": "none",
                "level": "warn",
                "action": "warning",
                "triggers": [{"level": "warn", "code": "sol_multi_report_prompt", "message": msg}],
                "metrics": {"report_evidence_paths": len(uniq_hits), "samples": uniq_hits[:5]},
                "solutions": build_solutions(["sol_multi_report_prompt"], tdir),
                "dismissed": True,
            })
            print(f"⚠ [Reviewer 输入收敛提醒] {msg}", file=sys.stderr)
        sys.exit(0)

    if action == "check-explore":
        # check-explore <target_dir> <conv_id> [coder_model] (reads prompt from stdin)
        tdir = sys.argv[2] if len(sys.argv) > 2 else ""
        cid = sys.argv[3] if len(sys.argv) > 3 else ""
        coder_model = sys.argv[4] if len(sys.argv) > 4 else (USER_CONFIG["models"].get("coder") or "default")
        prompt_text = sys.stdin.read()
        delim = r"[^\s`'\"、。，；：（）【】《》“”‘’<>()\[\],;:]"
        pat = re.compile(
            r"(?:(?:doc/)?worklog/(?:report|log|endpoint)/" + delim + r"+|"
            r"(?:[A-Za-z0-9_./-]+/)?evidence/" + delim + r"*|"
            r"[A-Za-z0-9_./-]+\.(?:csv|tsv|jsonl|log)(?=$|[\s`'\"、。，；：（）【】《》“”‘’<>()\[\],;:]))",
            re.IGNORECASE,
        )
        src_ext_re = re.compile(
            r"\.(?:c|cc|cpp|cxx|h|hh|hpp|hxx|cu|cuh|f|f90|f95|py|sh|bash|rs|go|ts|tsx|js|mjs|cmake)$",
            re.IGNORECASE,
        )
        raw_hits = pat.findall(prompt_text)
        uniq_hits = []
        wildcard_hits = []
        seen = set()
        for h in raw_hits:
            norm = h.rstrip(".,;:）)】`'\"").strip()
            norm = re.sub(r":\d+(?:[-–]\d+)?$", "", norm)
            if not norm or src_ext_re.search(norm):
                continue
            key = norm.lower()
            if key in seen:
                continue
            seen.add(key)
            uniq_hits.append(norm)
            if "*" in norm or "?" in norm or "{" in norm:
                wildcard_hits.append(norm)
        crit_n = THRESHOLDS["explore_prompt_reports_crit"]
        if len(uniq_hits) >= crit_n or wildcard_hits:
            sample = (wildcard_hits + [x for x in uniq_hits if x not in wildcard_hits])[:6]
            if wildcard_hits and len(uniq_hits) < crit_n:
                msg = f"explore-coder 提示词包含通配符批量报告/证据/数据读取（{', '.join(wildcard_hits[:3])}），易引发 Coder 碎步翻读多文件"
            else:
                msg = f"explore-coder 提示词直喂 {len(uniq_hits)} 份报告/日志/证据/CSV 路径（≥{crit_n} 份），易引发 Coder 碎步翻读多文件"
            append_alert({
                "conv_id": cid,
                "pid": os.getppid(),
                "cmd": "explore-coder",
                "model": coder_model,
                "dir": tdir,
                "session_id": "none",
                "level": "critical",
                "action": "blocked",
                "triggers": [{"level": "critical", "code": "explore_multi_report_prompt", "message": msg}],
                "metrics": {"report_evidence_paths": len(uniq_hits), "wildcard_hits": wildcard_hits[:4], "samples": sample},
                "solutions": build_solutions(["explore_exec_crit"], tdir),
            })
            print("⛔ [Coder 前置拦截] 检测到只读深查提示词直接列出了过多/批量报告、证据或数据路径（0 Token 止损）：", file=sys.stderr)
            print(f"  - {msg}", file=sys.stderr)
            print("  - 命中样例: " + ", ".join(sample), file=sys.stderr)
            print("✅ 正确做法：", file=sys.stderr)
            print("  1. 总指挥先运行 1 条本地 0-Token Python 脚本提取结构化统计表与精确「文件:行号」，再把精简摘要传给 Coder；", file=sys.stderr)
            print("  2. 若仅为广域多文件盘点，请改派 Reviewer（默认 Fast）执行 `askgpt --explore`；", file=sys.stderr)
            print("  3. 若确需 Coder 亲自直读上述多份文件，请附加 `--allow-reports`（仅跳过前置拦截，仍保留运行期熔断保护）或 `--force`。", file=sys.stderr)
            sys.exit(42)
        sys.exit(0)

    if action == "check-resume":
        # check-resume <sid> <target_dir> <conv_id> [model]
        sid = sys.argv[2] if len(sys.argv) > 2 else ""
        tdir = sys.argv[3] if len(sys.argv) > 3 else ""
        cid = sys.argv[4] if len(sys.argv) > 4 else ""
        coder_model = (sys.argv[5] if len(sys.argv) > 5 else "") or USER_CONFIG["models"].get("coder") or "default"
        ev = evaluate_astra_risk("resume", None, target_dir=tdir, session_id=sid, is_launch_check=True)
        if ev["level"] == "critical":
            append_alert({
                "conv_id": cid,
                "pid": os.getppid(),
                "cmd": "resume",
                "model": coder_model,
                "dir": tdir,
                "session_id": sid,
                "level": "critical",
                "action": "blocked",
                "triggers": ev["triggers"],
                "metrics": ev["metrics"],
                "solutions": ev["solutions"],
            })
            print("⛔ [Coder 熔断拦截] 检测到危险 --resume 操作，已禁止启动以防额度浪费：", file=sys.stderr)
            for t in ev["triggers"]:
                print(f"  - {t['message']}", file=sys.stderr)
            print("✅ 解决办法：", file=sys.stderr)
            for idx, sol in enumerate(ev["solutions"], 1):
                print(f"  {idx}. {sol['title']}：{sol['detail']}", file=sys.stderr)
                if sol.get("cmd"):
                    print(f"     推荐命令: {sol['cmd']}", file=sys.stderr)
            print("（如确需应急放行，可显式附加 --force 参数）", file=sys.stderr)
            sys.exit(42)
        sys.exit(0)

    if action == "watch":
        # watch <codex_pid> <parent_pid> <cmd> <log_path> <target_dir> <conv_id> [flag_file] [model]
        codex_pid = int(sys.argv[2])
        parent_pid = int(sys.argv[3])
        cmd = sys.argv[4]
        log_path = Path(sys.argv[5])
        tdir = sys.argv[6]
        cid = sys.argv[7] if len(sys.argv) > 7 else ""
        flag_file = Path(sys.argv[8]) if len(sys.argv) > 8 and sys.argv[8] else None
        coder_model = (sys.argv[9] if len(sys.argv) > 9 else "") or USER_CONFIG["models"].get("coder") or "default"
        if cmd not in ("work", "resume", "explore-coder", "explore-astra", "work-sol", "test", "review", "recheck", "explore"):
            sys.exit(0)
        recorded_warn_sigs = set()
        while True:
            time.sleep(5.0)
            try:
                os.kill(codex_pid, 0)
            except OSError:
                sys.exit(0)
            ev = evaluate_astra_risk(cmd, log_path, target_dir=tdir)
            if ev["level"] == "warn":
                sig = tuple(sorted(ev.get("trigger_codes") or []))
                if sig and sig not in recorded_warn_sigs:
                    recorded_warn_sigs.add(sig)
                    append_alert({
                        "conv_id": cid,
                        "pid": parent_pid,
                        "codex_pid": codex_pid,
                        "cmd": cmd,
                        "model": coder_model,
                        "dir": tdir,
                        "session_id": ev["metrics"].get("session_id", ""),
                        "level": "warn",
                        "action": "warning",
                        "triggers": ev["triggers"],
                        "metrics": ev["metrics"],
                        "solutions": ev["solutions"],
                        "dismissed": True,
                    })
                continue
            cfg = load_guard_config()
            if not cfg.get("auto_kill", True):
                continue
            if ev["level"] == "critical":
                # Write guard_flag BEFORE sending SIGTERM so parent askgpt wait() never misses exit 42,
                # then record actual termination outcome in alerts.jsonl.
                payload = {
                    "conv_id": cid,
                    "pid": parent_pid,
                    "codex_pid": codex_pid,
                    "cmd": cmd,
                    "model": coder_model,
                    "dir": tdir,
                    "session_id": ev["metrics"].get("session_id", ""),
                    "level": "critical",
                    "action": "terminated",
                    "triggers": ev["triggers"],
                    "metrics": ev["metrics"],
                    "solutions": ev["solutions"],
                }
                if flag_file:
                    try:
                        tmp_f = flag_file.with_suffix(".json.tmp")
                        tmp_f.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                        os.replace(tmp_f, flag_file)
                    except OSError as exc:
                        try:
                            with (STATE_DIR / "guard_errors.log").open("a", encoding="utf-8") as ef:
                                ef.write(f"{datetime.datetime.now().isoformat()} flag_write_failed {flag_file}: {exc}\n")
                        except OSError:
                            pass
                term_ok = bool(terminate_astra_job(0, codex_pid=codex_pid))
                payload["action"] = "terminated" if term_ok else "terminate_failed"
                payload["terminate_ok"] = term_ok
                append_alert(payload)
                sys.exit(0)


if __name__ == "__main__":
    _cli_main()
