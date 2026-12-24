"""Zero-dependency configuration loader facade for `.ai-devkit.yml` / `.ai-devkit.json`.

Re-exports all defaults, YAML helpers, and `DevKitConfig` from split submodules so every
existing `ai_devkit.config` import remains 100% compatible.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config_defaults import (
    CONFIG_FILENAMES,
    DEFAULT_GATES,
    DEFAULT_IMMUTABLE_JUDGE_PATHS,
    DEFAULT_REQUIRED_SKILLS,
    DEFAULT_TIER2_PREFIXES,
    DEFAULT_TIER3_LOCKFILES,
    DEFAULT_TIER3_PATTERNS,
    DEFAULT_TIER3_TEXT_KEYWORDS,
    _BOOL_TRUTHY,
    _parse_bool_flag,
)
from .config_schema import DevKitConfig
from .config_yaml import (
    _parse_scalar,
    _read_windows_user_env,
    _split_yaml_key_val,
    _strip_yaml_comment,
    get_env,
    parse_simple_yaml,
)


def find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for candidate in (cur, *cur.parents):
        if any((candidate / name).is_file() for name in CONFIG_FILENAMES) or (candidate / ".git").exists():
            return candidate
    return cur


def load_config(repo_root: Path | None = None, config_file: Path | None = None) -> DevKitConfig:
    root = find_repo_root(repo_root)
    chosen: Path | None = config_file
    if chosen is None:
        for name in CONFIG_FILENAMES:
            cand = root / name
            if cand.is_file():
                chosen = cand
                break

    raw: dict[str, Any] = {}
    if chosen and chosen.is_file():
        text = chosen.read_text(encoding="utf-8")
        if chosen.suffix.lower() == ".json":
            loaded = json.loads(text)
            raw = loaded if isinstance(loaded, dict) else {}
        else:
            raw = parse_simple_yaml(text)

    proj = raw.get("project") if isinstance(raw.get("project"), dict) else {}
    fg = raw.get("forge") if isinstance(raw.get("forge"), dict) else {}
    gl = raw.get("gitlab") if isinstance(raw.get("gitlab"), dict) else {}
    gh = raw.get("github") if isinstance(raw.get("github"), dict) else {}
    mc = raw.get("multica") if isinstance(raw.get("multica"), dict) else {}
    mm = raw.get("metamcp") if isinstance(raw.get("metamcp"), dict) else {}
    sk = raw.get("skills") if isinstance(raw.get("skills"), dict) else {}
    obs = raw.get("observability") if isinstance(raw.get("observability"), dict) else {}
    rt = raw.get("risk_tiers") if isinstance(raw.get("risk_tiers"), dict) else {}
    gt = raw.get("gates") if isinstance(raw.get("gates"), dict) else {}
    ci_sec = raw.get("ci") if isinstance(raw.get("ci"), dict) else {}
    rv = raw.get("review") if isinstance(raw.get("review"), dict) else {}
    orch = raw.get("orchestration") if isinstance(raw.get("orchestration"), dict) else {}
    raw_budget = orch.get("budget")
    orchestration_budget: dict[str, Any] = (
        {} if raw_budget is None else (dict(raw_budget) if isinstance(raw_budget, dict) else {"_invalid_root": raw_budget})
    )
    mq_sec = raw.get("merge_queue") if isinstance(raw.get("merge_queue"), dict) else {}

    def _tup(val: Any, default: tuple[str, ...]) -> tuple[str, ...]:
        if isinstance(val, (list, tuple)):
            return tuple(str(x).strip() for x in val if str(x).strip())
        return default

    def _list_of_dicts(val: Any) -> list[dict[str, Any]]:
        if not isinstance(val, list):
            return []
        return [dict(item) for item in val if isinstance(item, dict)]

    def _dedup_str_list(val: Any) -> Any:
        if val is None:
            return []
        if isinstance(val, (list, tuple)):
            if all(isinstance(x, str) and x.strip() for x in val):
                seen_vals: set[str] = set()
                out: list[str] = []
                for x in val:
                    s = x.strip()
                    low = s.lower()
                    if low not in seen_vals:
                        seen_vals.add(low)
                        out.append(s)
                return out
            return list(val)
        return val

    raw_profiles = mc.get("agent_profiles")
    agent_profiles: dict[str, dict[str, Any]] = {}
    if raw_profiles is not None and not isinstance(raw_profiles, dict):
        agent_profiles["<agent_profiles>"] = {"_invalid_root": raw_profiles}
    elif isinstance(raw_profiles, dict):
        seen_norm: dict[str, str] = {}
        for raw_name, raw_prof in raw_profiles.items():
            name = str(raw_name).strip()
            if not name:
                agent_profiles[f"__empty__:{len(agent_profiles)}"] = {"_invalid": raw_prof}
                continue
            low = name.lower()
            if low in seen_norm:
                agent_profiles[f"__dup__:{len(agent_profiles)}:{name}"] = {"_duplicate_of": seen_norm[low], "_name": name}
                continue
            seen_norm[low] = name
            if isinstance(raw_prof, dict):
                raw_mcp = raw_prof.get("mcp_config")
                agent_profiles[name] = {
                    "skills": _dedup_str_list(raw_prof.get("skills")),
                    "disabled_runtime_skills": _dedup_str_list(raw_prof.get("disabled_runtime_skills")),
                    "mcp_config": dict(raw_mcp) if isinstance(raw_mcp, dict) else raw_mcp,
                }
            else:
                agent_profiles[name] = {"_invalid": raw_prof}

    raw_projects = mc.get("projects")
    multica_projects: list[dict[str, Any]] = []
    if raw_projects is not None and not isinstance(raw_projects, list):
        multica_projects.append({"_invalid_root": raw_projects})
    elif isinstance(raw_projects, list):
        for item in raw_projects:
            if not isinstance(item, dict):
                multica_projects.append({"_invalid": item})
                continue
            r_name = item.get("name")
            r_desc = item.get("description")
            r_def = item.get("default")
            def_val: Any = False if r_def is None else r_def
            entry: dict[str, Any] = {
                "name": r_name.strip() if isinstance(r_name, str) else r_name,
                "description": "" if r_desc is None else (r_desc.strip() if isinstance(r_desc, str) else r_desc),
                "match_labels": _dedup_str_list(item.get("match_labels")),
                "match_path_prefixes": _dedup_str_list(item.get("match_path_prefixes")),
                "default": def_val,
            }
            if "id" in item and item["id"] is not None:
                entry["id"] = item["id"].strip() if isinstance(item["id"], str) else item["id"]
            multica_projects.append(entry)

    raw_autopilots = mc.get("autopilots")
    multica_autopilots: list[dict[str, Any]] = []
    if raw_autopilots is not None and not isinstance(raw_autopilots, list):
        multica_autopilots.append({"_invalid_root": raw_autopilots})
    elif isinstance(raw_autopilots, list):
        for item in raw_autopilots:
            if not isinstance(item, dict):
                multica_autopilots.append({"_invalid": item})
                continue
            r_title, r_agent = item.get("title"), item.get("assignee_agent")
            r_proj, r_prompt = item.get("project"), item.get("prompt")
            r_trigs = item.get("triggers")
            extra_keys = sorted({str(k) for k in item} - {"title", "assignee_agent", "project", "prompt", "triggers", "enabled"})
            ap_entry: dict[str, Any] = {
                "title": r_title.strip() if isinstance(r_title, str) else r_title,
                "assignee_agent": r_agent.strip() if isinstance(r_agent, str) else r_agent,
                "project": "" if "project" not in item or r_proj is None else r_proj,
                "prompt": "" if r_prompt is None else (r_prompt.strip() if isinstance(r_prompt, str) else r_prompt),
                "enabled": True if item.get("enabled") is None else item.get("enabled"),
                "triggers": [] if r_trigs is None else ([dict(t) if isinstance(t, dict) else t for t in r_trigs] if isinstance(r_trigs, list) else r_trigs),
            }
            if extra_keys:
                ap_entry["_extra_keys"] = extra_keys
            multica_autopilots.append(ap_entry)

    proj_name = str(proj.get("name") or root.name).strip()
    env_prefix = str(proj.get("env_prefix") or "AI_DEVKIT").strip().upper()
    forge_provider = str(fg.get("provider") or "auto").strip().lower()
    if forge_provider not in ("auto", "github", "gitlab", "dual"):
        forge_provider = "auto"

    gl_host = str(gl.get("host") or "").strip()
    gl_api = str(gl.get("api_url") or (f"https://{gl_host}/api/v4" if gl_host else "")).strip()

    ns_raw = mm.get("namespaces") if isinstance(mm.get("namespaces"), dict) else {}
    namespaces = {str(k): str(v) for k, v in ns_raw.items()}

    domains_raw = ci_sec.get("reuse_domains") if isinstance(ci_sec.get("reuse_domains"), dict) else {}
    reuse_domains = {
        str(k): [str(p).strip() for p in v if str(p).strip()]
        for k, v in domains_raw.items()
        if isinstance(v, list)
    }

    auth_seg_excl_raw = (
        rt.get("tier3_auth_segment_excludes")
        if isinstance(rt.get("tier3_auth_segment_excludes"), dict)
        else {}
    )
    tier3_auth_segment_excludes: dict[str, tuple[str, ...]] = {}
    for raw_seg, raw_paths in auth_seg_excl_raw.items():
        seg = str(raw_seg or "").strip().lower()
        if not seg or not isinstance(raw_paths, (list, tuple)):
            continue
        paths = tuple(str(p).strip() for p in raw_paths if str(p or "").strip())
        if paths:
            tier3_auth_segment_excludes[seg] = tier3_auth_segment_excludes.get(seg, ()) + paths

    raw_gate_opts = gt.get("options") if isinstance(gt.get("options"), dict) else gt.get("gate_options")
    gate_options: dict[str, dict[str, Any]] = {}
    if isinstance(raw_gate_opts, dict):
        for gname, gopts in raw_gate_opts.items():
            if isinstance(gopts, dict):
                gate_options[str(gname).strip()] = dict(gopts)
    for flat_key, target_gate, target_key in (
        ("required_gitignore", "evolution_sync", "required_gitignore"),
        ("require_non_empty_ledger", "evolution_sync", "require_non_empty_ledger"),
        ("extra_bypass_markers", "anti_cheat", "extra_bypass_markers"),
        ("file_sizes_exclude_tests", "file_sizes", "exclude_tests"),
    ):
        if flat_key in gt and gt[flat_key] is not None:
            bucket = gate_options.setdefault(target_gate, {})
            bucket.setdefault(target_key, gt[flat_key])

    mh_opts = gate_options.get("mr_hygiene") if isinstance(gate_options.get("mr_hygiene"), dict) else {}

    def _first_present(*vals: Any) -> Any:
        for v in vals:
            if v is not None:
                return v
        return False

    raw_two_team = _first_present(
        mh_opts.get("require_two_team_review"),
        gt.get("require_two_team_review"),
        rv.get("require_two_team_review"),
    )
    raw_auto_t2 = _first_present(
        mq_sec.get("auto_tier2_two_team"),
        rt.get("auto_tier2_two_team"),
        rv.get("auto_tier2_two_team"),
        ci_sec.get("auto_tier2_two_team"),
    )
    raw_req_rsha = _first_present(
        mh_opts.get("require_reviewed_sha"),
        gt.get("require_reviewed_sha"),
        rv.get("require_reviewed_sha"),
        mq_sec.get("require_reviewed_sha"),
    )
    raw_strict_id = _first_present(
        mq_sec.get("strict_reviewer_identity"),
        gt.get("strict_reviewer_identity"),
        rv.get("strict_reviewer_identity"),
    )
    raw_trusted_actors = (
        mq_sec.get("trusted_review_actors")
        if mq_sec.get("trusted_review_actors") is not None
        else rv.get("trusted_review_actors")
    )
    raw_freeze_red = mq_sec.get("freeze_on_main_red")
    raw_auto_revert = mq_sec.get("auto_revert_on_main_red")
    ac_opts = gate_options.get("anti_cheat") if isinstance(gate_options.get("anti_cheat"), dict) else {}
    raw_test_integrity = _first_present(gt.get("require_test_integrity"), ac_opts.get("require_test_integrity"))
    raw_min_diff_cov = _first_present(gt.get("min_diff_coverage_pct"), ac_opts.get("min_diff_coverage_pct"))
    raw_cov_path = gt.get("coverage_report_path") if gt.get("coverage_report_path") is not None else ac_opts.get("coverage_report_path")
    raw_req_allowed = _first_present(mh_opts.get("require_allowed_paths"), gt.get("require_allowed_paths"))
    ns_sec = raw.get("northstar") if isinstance(raw.get("northstar"), dict) else {}
    raw_max_escape = _first_present(obs.get("max_escape_rate_pct"), ns_sec.get("max_escape_rate_pct"))
    raw_ws = ci_sec.get("web_smoke") if isinstance(ci_sec.get("web_smoke"), dict) else {}
    acc_sec = raw.get("acceptance") if isinstance(raw.get("acceptance"), dict) else {}
    raw_holdout = acc_sec.get("holdout") if isinstance(acc_sec.get("holdout"), dict) else {}
    ws_dir = str(raw_ws.get("dir") or ci_sec.get("frontend_dir") or "").strip()
    ws_routes = _tup(raw_ws.get("routes"), _tup(ci_sec.get("frontend_routes"), ("/",)))
    ws_marker = str(raw_ws.get("marker") or ci_sec.get("qa_marker") or "<!-- ai-devkit-qa-smoke -->").strip()
    ci_web_smoke = {**dict(raw_ws), "dir": ws_dir, "routes": list(ws_routes), "marker": ws_marker}

    return DevKitConfig(
        repo_root=root,
        config_path=chosen,
        project_name=proj_name,
        project_slug=str(proj.get("slug") or "").strip(),
        project_profile=str(proj.get("profile") or "").strip().lower(),
        project_stacks=_tup(proj.get("stacks"), ("python",)),
        allowed_slugs=_tup(proj.get("allowed_slugs"), ()),
        default_branch=str(proj.get("default_branch") or "main").strip(),
        work_item_prefix=str(proj.get("work_item_prefix") or "TASK").strip().upper(),
        env_prefix=env_prefix,
        forge_provider=forge_provider,
        gitlab_host=gl_host,
        gitlab_api_url=gl_api,
        gitlab_project_id=str(gl.get("project_id") or "").strip(),
        gitlab_ci_python_image=str(gl.get("ci_python_image") or "python:3.12-slim").strip(),
        gitlab_runner_tags=_tup(gl.get("runner_tags"), ("docker", "linux")),
        github_repo=str(gh.get("repo") or "").strip(),
        github_api_url=str(gh.get("api_url") or "https://api.github.com").strip().rstrip("/"),
        github_runner=str(gh.get("runner") or "ubuntu-latest").strip(),
        github_labels_path=str(gh.get("labels_path") or ".github/labels.yml").strip(),
        multica_url=str(mc.get("url") or "").strip().rstrip("/"),
        multica_workspace_slug=str(mc.get("workspace_slug") or proj_name).strip(),
        multica_workspace_id=str(mc.get("workspace_id") or "").strip(),
        multica_sandbox_agent=str(mc.get("sandbox_agent") or f"{proj_name}-sandbox-agent").strip(),
        multica_ignore_work_items=_tup(mc.get("ignore_work_items"), ()),
        multica_kb_root_folder_id=str(mc.get("kb_root_folder_id") or "").strip(),
        multica_kb_mirrors=_list_of_dicts(mc.get("kb_mirrors")),
        multica_agent_profiles=agent_profiles,
        multica_projects=multica_projects,
        multica_autopilots=multica_autopilots,
        metamcp_url=str(mm.get("url") or "").strip().rstrip("/"),
        metamcp_default_namespace=str(mm.get("default_namespace") or f"{proj_name}-readonly").strip(),
        metamcp_server_name=str(mm.get("server_name") or f"{proj_name}-mcp").strip(),
        metamcp_namespaces=namespaces,
        skills_authority_dir=str(sk.get("authority_dir") or ".agents/skills").strip(),
        skills_mirrors=_tup(sk.get("mirrors"), (".claude/skills", ".cursor/skills")),
        team_skill_registry_url=str(sk.get("team_registry_url") or "").strip(),
        langfuse_url=str(obs.get("langfuse_url") or "").strip().rstrip("/"),
        northstar_max_escape_rate_pct=float(raw_max_escape) if raw_max_escape is not False else 5.0,
        max_ai_net_lines=int(rt.get("max_ai_net_lines") or 350),
        max_ai_business_files=int(rt.get("max_ai_business_files") or 8),
        max_gc_diff_lines=int(rt.get("max_gc_diff_lines") or 200),
        max_repair_rounds=int(rt.get("max_repair_rounds") or 2),
        tier3_patterns=_tup(rt.get("tier3_patterns"), DEFAULT_TIER3_PATTERNS),
        tier3_lockfiles=_tup(rt.get("tier3_lockfiles"), DEFAULT_TIER3_LOCKFILES),
        tier3_auth_paths=_tup(rt.get("tier3_auth_paths"), ()),
        tier3_auth_segment_excludes=tier3_auth_segment_excludes,
        tier3_text_keywords=_tup(rt.get("tier3_text_keywords"), DEFAULT_TIER3_TEXT_KEYWORDS),
        tier2_prefixes=_tup(rt.get("tier2_prefixes"), DEFAULT_TIER2_PREFIXES),
        enabled_gates=_tup(gt.get("enabled"), DEFAULT_GATES),
        require_two_team_review=_parse_bool_flag(raw_two_team),
        require_reviewed_sha=_parse_bool_flag(raw_req_rsha),
        strict_reviewer_identity=_parse_bool_flag(raw_strict_id),
        trusted_review_actors=_tup(raw_trusted_actors, ()),
        require_test_integrity=_parse_bool_flag(raw_test_integrity),
        min_diff_coverage_pct=float(raw_min_diff_cov or 0.0),
        coverage_report_path=str(raw_cov_path or "").strip(),
        require_allowed_paths=_parse_bool_flag(raw_req_allowed),
        gate_workers=int(gt.get("workers") or 0),
        custom_gates=_list_of_dicts(gt.get("custom_gates")),
        immutable_judge_paths=_tup(gt.get("immutable_judge_paths"), DEFAULT_IMMUTABLE_JUDGE_PATHS),
        max_file_lines=int(gt.get("max_file_lines") or 800),
        max_root_agents_lines=int(gt.get("max_root_agents_lines") or 120),
        max_blob_bytes=int(gt.get("max_blob_bytes") or 1024 * 1024),
        baselines_dir=str(gt.get("baselines_dir") or "tools/gates/baselines").strip(),
        ledger_path=str(gt.get("ledger_path") or "tools/evolution/ledger.jsonl").strip(),
        required_agents=_tup(gt.get("required_agents"), ("AGENTS.md",)),
        required_skills=_tup(gt.get("required_skills"), DEFAULT_REQUIRED_SKILLS),
        boundary_rules=_list_of_dicts(gt.get("boundary_rules")),
        gate_options=gate_options,
        ci_reuse_domains=reuse_domains,
        ci_npm_registry=str(ci_sec.get("npm_registry") or "").strip(),
        ci_pip_index_url=str(ci_sec.get("pip_index_url") or "").strip(),
        ci_cache_dir=str(ci_sec.get("cache_dir") or "").strip(),
        ci_frontend_dir=ws_dir,
        ci_frontend_routes=ws_routes,
        ci_qa_marker=ws_marker,
        ci_test_command=str(ci_sec.get("test_command") or "").strip(),
        ci_lint_command=str(ci_sec.get("lint_command") or "").strip(),
        ci_typecheck_command=str(ci_sec.get("typecheck_command") or "").strip(),
        ci_build_command=str(ci_sec.get("build_command") or "").strip(),
        ci_web_smoke=ci_web_smoke,
        ci_pytest_db_patterns=_tup(ci_sec.get("pytest_db_patterns"), ()),
        ci_pytest_pg_env_keys=_tup(ci_sec.get("pytest_pg_env_keys"), ()),
        acceptance_holdout=dict(raw_holdout),
        review_marker=str(rv.get("marker") or "<!-- ai-devkit-review -->").strip(),
        inline_marker_prefix=str(rv.get("inline_marker_prefix") or "ai-devkit-inline").strip(),
        diag_marker=str(rv.get("diag_marker") or "<!-- ai-devkit-ci-diagnostic -->").strip(),
        overlap_note_prefix=str(rv.get("overlap_note_prefix") or "ai-devkit-mr-overlap").strip(),
        mq_status_marker=str(rv.get("mq_status_marker") or "<!-- ai-devkit-mq-status -->").strip(),
        conflict_marker=str(rv.get("conflict_marker") or "<!-- ai-devkit-mq-conflict -->").strip(),
        stacked_target_marker=str(rv.get("stacked_target_marker") or "<!-- ai-devkit-stacked-target-warn -->").strip(),
        fix_marker_prefix=str(rv.get("fix_marker_prefix") or "ai-devkit-fix-review").strip(),
        review_artifact_path=str(rv.get("artifact_path") or "artifacts/mr-review.json").strip(),
        review_fix_agent=str(rv.get("fix_agent") or "").strip(),
        review_fix_backend=str(rv.get("fix_backend") or orch.get("backend") or "auto").strip().lower(),
        review_fix_workflow=str(rv.get("fix_workflow") or "agent-autofix.yml").strip(),
        review_fix_webhook_url=str(rv.get("fix_webhook_url") or orch.get("webhook_url") or "").strip(),
        orchestration_budget=orchestration_budget,
        review_skip_paths=_tup(rv.get("skip_paths"), ()),
        review_domain_contracts=_list_of_dicts(rv.get("domain_contracts")),
        review_author_family_overrides={
            str(k).strip().lower(): str(v).strip().lower()
            for k, v in (rv.get("author_family_overrides") if isinstance(rv.get("author_family_overrides"), dict) else {}).items()
            if str(k).strip() and str(v).strip()
        },
        review_bot_routing={
            str(k).strip().lower(): str(v).strip()
            for k, v in (rv.get("bot_routing") if isinstance(rv.get("bot_routing"), dict) else {}).items()
            if str(k).strip() and str(v).strip()
        },
        review_bot_routing_rules=_list_of_dicts(rv.get("bot_routing_rules")),
        review_bot_escalation_order=_tup(rv.get("bot_escalation_order"), ()),
        fixing_timeout_minutes=int(rv.get("fixing_timeout_minutes") or 30),
        mq_require_ai_zero_p1_tiers=_tup(
            rt.get("mq_require_ai_zero_p1_tiers")
            if rt.get("mq_require_ai_zero_p1_tiers") is not None
            else rv.get("mq_require_ai_zero_p1_tiers"),
            ("Tier-1",),
        ),
        auto_tier2_two_team=_parse_bool_flag(raw_auto_t2),
        mq_freeze_on_main_red=True if raw_freeze_red is None else _parse_bool_flag(raw_freeze_red),
        mq_auto_revert_on_main_red=_parse_bool_flag(raw_auto_revert),
        large_mr_logic_lines=int(rv.get("large_mr_logic_lines") or 600),
        large_mr_logic_files=int(rv.get("large_mr_logic_files") or 12),
        chunk_char_limit=int(rv.get("chunk_char_limit") or 18000),
        max_chunks=int(rv.get("max_chunks") or 6),
        max_inline_p1=int(rv.get("max_inline_p1") or 5),
    )
