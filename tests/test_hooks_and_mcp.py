#!/usr/bin/env python3
"""Integration tests for hook_runner.py, mcp_server.py, and v2.0 CLI commands."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

from skill_vault import SkillVault  # noqa: E402
import mcp_server  # noqa: E402
import skill_router  # noqa: E402


class TestHooksAndMCP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp.name).resolve()
        self.skills_dir = self.base_dir / "skills"
        self.archive_dir = self.base_dir / "skill_archive"
        self.mgr = SkillVault(base_dir=str(self.base_dir))
        self.mgr.init()

        # Seed two domain skills in L2
        self._add_archived_skill(
            "cloud-sql-postgres-monitor",
            "Cloud SQL",
            "Optimize slow PostgreSQL queries and analyze pg_stat_statements locks.",
            version="1.0.0",
            extras={"references/queries.md": "# Slow Query Recipes\nSELECT * FROM pg_stat_activity;"},
        )
        self._add_archived_skill(
            "mujoco-mjcf-author",
            "Robotics & MuJoCo",
            "Author and validate MuJoCo MJCF XML joints, actuators, and collision meshes.",
            version="1.0.0",
        )
        self.mgr.reindex()

    def tearDown(self):
        self.tmp.cleanup()

    def _add_archived_skill(self, name, category, description, version="1.0", extras=None):
        sdir = self.archive_dir / "skills" / name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {name}\nversion: {version}\ndescription: {description}\n---\n\n# {name}\n\n{description}\n",
            encoding="utf-8",
        )
        if extras:
            for rel, body in extras.items():
                fp = sdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8")
        manifest = self.mgr.load_manifest()
        manifest.append({
            "name": name,
            "category": category,
            "original_path": f"skills/{name}",
            "archived_path": f"skill_archive/skills/{name}",
        })
        self.mgr.save_manifest(manifest)

    def _run_hook(self, payload_str, event=None, harness="auto"):
        cmd = [sys.executable, str(SCRIPT_DIR / "hook_runner.py"), "--base-dir", str(self.base_dir), "--harness", harness]
        if event:
            cmd.extend(["--event", event])
        res = subprocess.run(cmd, input=payload_str, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(res.returncode, 0, f"Hook stderr: {res.stderr}")
        return json.loads(res.stdout)

    # --- Antigravity PreInvocation Tests ---

    def test_antigravity_preinvocation_injection_dedup_and_shortcircuit(self):
        """Test PreInvocation injects on domain turn, short-circuits repeat invocation, and skips re-injection."""
        # 1. Turn 1, invocation 1: domain prompt -> injects cloud-sql-postgres-monitor
        out1 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-abc",
            "invocationNum": 1,
            "initialNumSteps": 2,
            "lastUserInput": "Help me optimize a slow postgres query in Cloud SQL",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertIn("injectSteps", out1)
        sys_msg = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("cloud-sql-postgres-monitor", sys_msg)
        self.assertIn("references/queries.md", sys_msg)
        self.assertEqual(out1["injectSteps"][0]["systemMessage"]["metadata"], {})

        # 2. Turn 1, invocation 2 (tool loop on same input) -> short-circuits to {}
        out2 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-abc",
            "invocationNum": 2,
            "initialNumSteps": 2,
            "lastUserInput": "Help me optimize a slow postgres query in Cloud SQL",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertEqual(out2, {})

        # 3. Turn 2, same conversation, same domain -> already injected skill is deduplicated out
        out3 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-abc",
            "invocationNum": 1,
            "initialNumSteps": 8,
            "lastUserInput": "How do I check pg_stat_statements for that slow postgres query?",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertEqual(out3, {})

        # 4. Separate conversationId -> gets fresh injection
        out4 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-other",
            "invocationNum": 1,
            "initialNumSteps": 1,
            "lastUserInput": "Optimize slow postgres query",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertIn("injectSteps", out4)

    def test_protojson_zero_indexed_repeat_and_pointer_dedup(self):
        """Protojson omits invocationNum=0 on first call; repeat call and pointer re-surfacing must dedup."""
        # Turn 1, call 0 (invocationNum omitted as in protojson)
        p_txt = "Debug mujoco mjcf joints"
        out0 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-proto",
            "initialNumSteps": 1,
            "lastUserInput": p_txt,
        }))
        self.assertIn("injectSteps", out0)

        # Turn 1, call 1 (invocationNum=1, identical prompt after tool call) -> must short-circuit!
        out1 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-proto",
            "invocationNum": 1,
            "initialNumSteps": 1,
            "lastUserInput": p_txt,
        }))
        self.assertEqual(out1, {})

        # Cross-turn pointer dedup: switch to pointer mode on fresh conv
        self.mgr.manage_config(set_routing=[["mode", "pointer"]])
        ptr1 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ptr",
            "lastUserInput": "Optimize slow postgres query",
        }))
        self.assertIn("injectSteps", ptr1)
        self.assertIn("cloud-sql-postgres-monitor", ptr1["injectSteps"][0]["systemMessage"]["systemMessage"])

        ptr2 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ptr",
            "lastUserInput": "Check pg_stat_statements for postgres query",
        }))
        self.assertEqual(ptr2, {})

    def test_antigravity_generic_and_corrupt_inputs_fail_safe(self):
        """Generic prompts and corrupt stdin JSON always return {} with exit code 0."""
        out_generic = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-gen",
            "invocationNum": 1,
            "lastUserInput": "Refactor this Python function to be cleaner",
        }))
        self.assertEqual(out_generic, {})

        out_corrupt = self._run_hook("{this is not valid json!!")
        self.assertEqual(out_corrupt, {})

        # Missing archive fails safe
        empty_dir = Path(self.tmp.name) / "no_archive"
        empty_dir.mkdir(exist_ok=True)
        res = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "hook_runner.py"), "--base-dir", str(empty_dir)],
            input=json.dumps({"hookEventName": "PreInvocation", "lastUserInput": "alloydb"}),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout), {})

    def test_antigravity_ui_notice_option(self):
        """Setting show_ui_notice=true adds user_markdown note without breaking model message."""
        self.mgr.manage_config(set_routing=[["show_ui_notice", "true"]])
        out = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ui",
            "invocationNum": 1,
            "lastUserInput": "Debug mujoco mjcf joints",
        }))
        self.assertIn("injectSteps", out)
        meta = out["injectSteps"][0]["systemMessage"]["metadata"]
        self.assertIn("user_markdown", meta)
        self.assertIn("mujoco-mjcf-author", meta["user_markdown"])

    # --- SessionStart + Hook Dependency Protection Tests ---

    def test_session_start_sync_and_hook_dependency_protection(self):
        """SessionStart ingests new plugin skills, prunes non-core, protects hook deps, and outputs {}."""
        plugins_dir = self.base_dir / "plugins"
        dak_dir = plugins_dir / "data-agent-kit-plugin"
        (dak_dir / "skills" / "dak-setup" / "scripts").mkdir(parents=True, exist_ok=True)
        (dak_dir / "skills" / "dak-setup" / "SKILL.md").write_text(
            "---\nname: dak-setup\ndescription: Setup hook helper.\n---\n# dak-setup\n", encoding="utf-8"
        )
        (dak_dir / "skills" / "dak-setup" / "scripts" / "dak-setup.js").write_text("// hook", encoding="utf-8")
        (dak_dir / "hooks.json").write_text(
            json.dumps({"dak-sync": {"SessionStart": [{"type": "command", "command": "node skills/dak-setup/scripts/dak-setup.js sync"}]}}),
            encoding="utf-8",
        )

        # Unprotected plugin skill
        extra_skill = plugins_dir / "data-agent-kit-plugin" / "skills" / "bigquery-extra"
        extra_skill.mkdir(parents=True, exist_ok=True)
        (extra_skill / "SKILL.md").write_text(
            "---\nname: bigquery-extra\ndescription: BigQuery helper.\n---\n# bq\n", encoding="utf-8"
        )

        out = self._run_hook(json.dumps({
            "hookEventName": "SessionStart",
            "conversationId": "conv-ss",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertEqual(out, {})

        # Non-core skill was ingested into archive and pruned from active L1
        self.assertFalse(extra_skill.exists())
        self.assertTrue((self.archive_dir / "skills" / "bigquery-extra" / "SKILL.md").exists())
        # Hook-referenced dak-setup was preserved on disk!
        self.assertTrue((dak_dir / "skills" / "dak-setup" / "scripts" / "dak-setup.js").exists())
        # Pre-built search_index.json was updated
        self.assertTrue((self.archive_dir / "search_index.json").exists())

    # --- Claude Code & Gemini CLI Harnesses ---

    def test_claude_and_gemini_cli_hook_formats(self):
        """Claude Code UserPromptSubmit and Gemini CLI BeforeAgent return native hookSpecificOutput."""
        claude_out = self._run_hook(json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "session_id": "claude-1",
            "prompt": "Validate mujoco mjcf joint limits",
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(claude_out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn("mujoco-mjcf-author", claude_out["hookSpecificOutput"]["additionalContext"])

        gemini_out = self._run_hook(json.dumps({
            "hook_event_name": "BeforeAgent",
            "session_id": "gem-1",
            "prompt": "Validate mujoco mjcf joint limits",
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(gemini_out["hookSpecificOutput"]["hookEventName"], "BeforeAgent")
        self.assertIn("mujoco-mjcf-author", gemini_out["hookSpecificOutput"]["additionalContext"])

    # --- Read-Only MCP Stdio Server Tests ---

    def _communicate_mcp_newline(self, messages, base_dir=None):
        stdin_payload = "".join(json.dumps(m) + "\n" for m in messages).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "mcp_server.py"), "--base-dir", str(base_dir or self.base_dir)],
            input=stdin_payload,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, f"MCP stderr: {proc.stderr.decode('utf-8', errors='replace')}")
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        return [json.loads(ln) for ln in lines]

    def _communicate_mcp_content_length(self, messages):
        chunks = []
        for m in messages:
            body = json.dumps(m).encode("utf-8")
            chunks.append(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "mcp_server.py"), "--base-dir", str(self.base_dir)],
            input=b"".join(chunks),
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, f"MCP stderr: {proc.stderr.decode('utf-8', errors='replace')}")
        raw = proc.stdout
        responses = []
        idx = 0
        while idx < len(raw):
            hdr_end = raw.find(b"\r\n\r\n", idx)
            self.assertNotEqual(hdr_end, -1, f"Missing Content-Length header end in {raw[idx:]!r}")
            hdr = raw[idx:hdr_end].decode("ascii")
            clen = int(hdr.split(":", 1)[1].strip())
            body_start = hdr_end + 4
            body = raw[body_start : body_start + clen]
            responses.append(json.loads(body.decode("utf-8")))
            idx = body_start + clen
        return responses

    def test_mcp_server_newline_and_content_length(self):
        """Test initialize, tools/list, search_skills, load_skill, companion files, and traversal defense."""
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": ""}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": "postgres slow query"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "cloud-sql-postgres-monitor"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "cloud-sql-postgres-monitor", "file": "references/queries.md"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "cloud-sql-postgres-monitor", "file": "../mujoco-mjcf-author/SKILL.md"}}},
        ]

        for label, runner in [("newline", self._communicate_mcp_newline), ("content_length", self._communicate_mcp_content_length)]:
            with self.subTest(framing=label):
                resps = runner(requests)
                # Notification produces no response -> 7 responses expected
                self.assertEqual(len(resps), 7)
                by_id = {r["id"]: r for r in resps}

                # 1. initialize
                self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "skill-vault")
                # 2. tools/list
                tools = by_id[2]["result"]["tools"]
                self.assertEqual([t["name"] for t in tools], ["search_skills", "list_skills", "load_skill"])
                for t in tools:
                    self.assertTrue(t["annotations"]["readOnlyHint"])
                    self.assertFalse(t["annotations"]["destructiveHint"])
                # 3. search_skills empty query -> categories summary
                cat_data = json.loads(by_id[3]["result"]["content"][0]["text"])
                self.assertEqual(cat_data["total_skills"], 2)
                # 4. search_skills query
                srch_data = json.loads(by_id[4]["result"]["content"][0]["text"])
                self.assertEqual(srch_data["results"][0]["name"], "cloud-sql-postgres-monitor")
                # 5. load_skill main SKILL.md
                self.assertFalse(by_id[5]["result"]["isError"])
                self.assertIn("pg_stat_statements", by_id[5]["result"]["content"][0]["text"])
                # 6. load_skill companion file
                self.assertFalse(by_id[6]["result"]["isError"])
                self.assertIn("pg_stat_activity", by_id[6]["result"]["content"][0]["text"])
                # 7. path traversal rejected
                self.assertTrue(by_id[7]["result"]["isError"])
                self.assertIn("traversal", by_id[7]["result"]["content"][0]["text"].lower())

    def test_mcp_list_skills_and_search_pagination(self):
        """list_skills returns >25 skills in one compact call; search_skills supports offset pagination."""
        list_base = Path(self.tmp.name) / "list_vault"
        list_base.mkdir(parents=True, exist_ok=True)
        list_mgr = SkillVault(base_dir=str(list_base))
        list_mgr.init()
        manifest = []
        for i in range(30):
            name = f"big-skill-{i:02d}"
            sdir = list_base / "skill_archive" / "skills" / name
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(
                f"---\nname: {name}\nversion: 1.0\ndescription: Description for {name}.\n---\n\n# {name}\n",
                encoding="utf-8",
            )
            manifest.append({
                "name": name,
                "category": "Big Category",
                "original_path": f"skills/{name}",
                "archived_path": f"skill_archive/skills/{name}",
            })
        for i in range(2):
            name = f"small-skill-{i:02d}"
            sdir = list_base / "skill_archive" / "skills" / name
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(
                f"---\nname: {name}\nversion: 1.0\ndescription: Description for {name}.\n---\n\n# {name}\n",
                encoding="utf-8",
            )
            manifest.append({
                "name": name,
                "category": "Small Category",
                "original_path": f"skills/{name}",
                "archived_path": f"skill_archive/skills/{name}",
            })
        list_mgr.save_manifest(manifest)
        list_mgr.reindex()

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_skills", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_skills", "arguments": {"category": "big category", "include_descriptions": True}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_skills", "arguments": {"category": "NoSuchCategory"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": "", "category": "Big Category", "limit": 25, "offset": 25}}},
        ]
        resps = self._communicate_mcp_newline(requests, base_dir=list_base)
        by_id = {r["id"]: json.loads(r["result"]["content"][0]["text"]) for r in resps}

        self.assertEqual(by_id[1]["total_skills"], 32)
        self.assertEqual(by_id[1]["category_count"], 2)
        big_cat = next(c for c in by_id[1]["categories"] if c["category"] == "Big Category")
        self.assertEqual(big_cat["count"], 30)
        self.assertEqual(len(big_cat["skills"]), 30)
        self.assertIsInstance(big_cat["skills"][0], str)

        self.assertEqual(by_id[2]["total_skills"], 30)
        self.assertEqual(len(by_id[2]["categories"][0]["skills"]), 30)
        self.assertIsInstance(by_id[2]["categories"][0]["skills"][0], dict)
        self.assertIn("name", by_id[2]["categories"][0]["skills"][0])
        self.assertIn("description", by_id[2]["categories"][0]["skills"][0])

        self.assertEqual(by_id[3]["total_skills"], 0)
        self.assertEqual(by_id[3]["available_categories"], ["Big Category", "Small Category"])

        self.assertEqual(by_id[4]["total_matches"], 30)
        self.assertEqual(by_id[4]["offset"], 25)
        self.assertEqual(by_id[4]["count"], 5)

    def test_mcp_short_query_and_fallback_ranking(self):
        """Short queries like 'uv' match accurately, unknown short queries return 0, and fallback ranks name > description."""
        self._add_archived_skill("uv", "Science & Biomedicine", "Install uv Python package manager.")
        self._add_archived_skill("alpha-protein", "Science & Biomedicine", "Analyze proteins with no short token.")
        self._add_archived_skill("xy-tool", "Science & Biomedicine", "Helper tool.")
        self._add_archived_skill("beta-tool", "Science & Biomedicine", "Contains proxy fragment.")
        self.mgr.reindex()

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": "uv", "category": "Science & Biomedicine"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": "zx", "category": "Science & Biomedicine"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_skills", "arguments": {"query": "xy", "category": "Science & Biomedicine"}}},
        ]
        resps = self._communicate_mcp_newline(requests)
        by_id = {r["id"]: json.loads(r["result"]["content"][0]["text"]) for r in resps}

        uv_names = [r["name"] for r in by_id[1]["results"]]
        self.assertGreaterEqual(len(uv_names), 1)
        self.assertEqual(uv_names[0], "uv")
        self.assertNotIn("alpha-protein", uv_names)

        self.assertEqual(by_id[2]["count"], 0)
        self.assertEqual(by_id[2]["results"], [])

        xy_names = [r["name"] for r in by_id[3]["results"]]
        self.assertEqual(xy_names, ["xy-tool", "beta-tool"])

    def test_mcp_index_memory_cache_and_invalidation(self):
        """_load_index caches parsed index in memory and invalidates when search_index.json changes on disk."""
        mcp_server.clear_index_cache()
        orig_loader = skill_router.load_or_build_index
        with mock.patch.object(skill_router, "load_or_build_index", wraps=orig_loader) as spy:
            d1 = mcp_server._load_index(self.base_dir, self.archive_dir)
            d2 = mcp_server._load_index(self.base_dir, self.archive_dir)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(len(d1["skills"]), 2)
            self.assertIs(d1, d2)

            self._add_archived_skill("bigquery-sql", "BigQuery & Data Warehouse", "Optimize BigQuery SQL queries.")
            self.mgr.reindex()

            d3 = mcp_server._load_index(self.base_dir, self.archive_dir)
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(len(d3["skills"]), 3)
        mcp_server.clear_index_cache()

    def test_mcp_load_skill_section_line_range_and_runtime_dir(self):
        """load_skill supports section, start_line/end_line, and runtime_dir headers + companion resolution."""
        rt_base = Path(self.tmp.name) / "rt_mcp_vault"
        rt_base.mkdir(parents=True, exist_ok=True)
        rmgr = SkillVault(base_dir=str(rt_base))
        rmgr.init()

        arch_dir = rt_base / "skill_archive" / "skills" / "multi-sec"
        (arch_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (arch_dir / "SKILL.md").write_text(
            "---\nname: multi-sec\ndescription: Multi-section skill.\n---\n"
            "# Overview\nIntro line 1\nIntro line 2\n"
            "## Physics Audit\nAudit line A\nAudit line B\n"
            "### Sub Remediation\nFix step 1\n"
            "## Output Format\nFinal summary\n",
            encoding="utf-8",
        )
        (arch_dir / "scripts" / "tool.py").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")

        rt_dir = rt_base / "plugins" / "rt-plug" / "skills" / "multi-sec"
        (rt_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (rt_dir / "scripts" / "tool.py").write_text("rt_line1\nrt_line2\nrt_line3\nrt_line4\n", encoding="utf-8")

        rmgr.save_manifest([{
            "name": "multi-sec",
            "category": "Testing",
            "original_path": "plugins/rt-plug/skills/multi-sec",
            "archived_path": "skill_archive/skills/multi-sec",
            "runtime_dir": "plugins/rt-plug/skills/multi-sec",
            "relocation_mode": "runtime_in_place",
        }])
        rmgr.reindex()

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "multi-sec", "section": "Physics Audit"}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "multi-sec", "section": "output"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "multi-sec", "section": "Missing Section"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "multi-sec", "start_line": 6, "end_line": 8}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "load_skill", "arguments": {"name": "multi-sec", "file": "scripts/tool.py", "start_line": 2, "end_line": 3}}},
        ]
        resps = self._communicate_mcp_newline(requests, base_dir=rt_base)
        by_id = {r["id"]: r["result"] for r in resps}

        # 1. Exact heading match includes nested ### subsection and stops before next ## heading; reports runtime_dir
        t1 = by_id[1]["content"][0]["text"]
        self.assertFalse(by_id[1]["isError"])
        self.assertIn(f"Directory: {rt_dir.resolve()}", t1)
        self.assertIn(f"Archive Directory: {arch_dir.resolve()}", t1)
        self.assertIn("Section: Physics Audit", t1)
        self.assertIn("Audit line A", t1)
        self.assertIn("Sub Remediation", t1)
        self.assertNotIn("Final summary", t1)

        # 2. Substring case-insensitive heading match
        t2 = by_id[2]["content"][0]["text"]
        self.assertFalse(by_id[2]["isError"])
        self.assertIn("Section: Output Format", t2)
        self.assertIn("Final summary", t2)

        # 3. Missing section returns error + available headings
        t3 = by_id[3]["content"][0]["text"]
        self.assertTrue(by_id[3]["isError"])
        self.assertIn("Available headings:", t3)
        self.assertIn("Physics Audit", t3)

        # 4. Line-range read on SKILL.md
        t4 = by_id[4]["content"][0]["text"]
        self.assertFalse(by_id[4]["isError"])
        self.assertIn("Lines: 6-8", t4)

        # 5. Companion file reads from runtime_dir first and slices line range
        t5 = by_id[5]["content"][0]["text"]
        self.assertFalse(by_id[5]["isError"])
        self.assertIn("rt_line2\nrt_line3", t5)
        self.assertNotIn("rt_line4", t5)

    # --- CLI Commands: recategorize --auto, dedupe, route, stats, setup -> uninstall ---

    def test_recategorize_auto_and_dedupe(self):
        """Test recategorize --auto and dedupe consolidation."""
        self._add_archived_skill("gmail", "General & Utility Skills", "Send emails via Gmail.")
        self._add_archived_skill("firebase_auth_basics", "General & Utility Skills", "Firebase authentication setup.")
        self._add_archived_skill("bigquery-sql", "BigQuery & Data Warehouse", "BigQuery SQL v2.", version="v2")
        self._add_archived_skill("bigquery_sql", "BigQuery & Data Warehouse", "BigQuery SQL v1.", version="v1")

        self.assertEqual(self.mgr.recategorize(auto=True), 0)
        manifest_map = {m["name"]: m["category"] for m in self.mgr.load_manifest()}
        self.assertEqual(manifest_map["gmail"], "Google Workspace")
        self.assertEqual(manifest_map["firebase_auth_basics"], "Firebase")

        self.assertEqual(self.mgr.dedupe(), 0)
        manifest_after = {m["name"] for m in self.mgr.load_manifest()}
        self.assertIn("bigquery-sql", manifest_after)
        self.assertNotIn("bigquery_sql", manifest_after)
        self.assertFalse((self.archive_dir / "skills" / "bigquery_sql").exists())

    def test_dedupe_extended_matching_and_newer_version_selection(self):
        """dedupe catches separator-stripped, frontmatter-name, identical-content, and nested metadata.version duplicates."""
        dedupe_base = Path(self.tmp.name) / "dedupe_vault"
        dedupe_base.mkdir(parents=True, exist_ok=True)
        dmgr = SkillVault(base_dir=str(dedupe_base))
        dmgr.init()
        arch_skills = dedupe_base / "skill_archive" / "skills"

        def _write_skill(folder, body, mtime_val):
            sdir = arch_skills / folder
            sdir.mkdir(parents=True, exist_ok=True)
            md = sdir / "SKILL.md"
            md.write_text(body, encoding="utf-8")
            os.utime(md, (mtime_val, mtime_val))
            return {
                "name": folder,
                "category": "Testing",
                "original_path": f"skills/{folder}",
                "archived_path": f"skill_archive/skills/{folder}",
            }

        t0 = 1760000000.0
        manifest = [
            # 1. Separator-stripped (older vs newer mtime)
            _write_skill("science_skills_common", "---\nname: science_skills_common\ndescription: Common package.\n---\n# Old\n", t0),
            _write_skill("scienceskillscommon", "---\nname: scienceskillscommon\ndescription: Common package.\n---\n# New\n", t0 + 10),
            # 2. Frontmatter name alias across different folder names
            _write_skill("legacy-bq-copy", "---\nname: bigquery-helper\nversion: 1.0\ndescription: Old helper.\n---\n# Old\n", t0 + 20),
            _write_skill("modern-bq", "---\nname: bigquery-helper\nversion: 2.0\ndescription: New helper.\n---\n# New\n", t0),
            # 3. Identical SKILL.md content hash (>= 64 bytes, no frontmatter name)
            _write_skill("notes-old", "# Shared Notes\nThis identical reference body is well over sixty-four bytes in length for deduplication.\n", t0),
            _write_skill("notes-new", "# Shared Notes\nThis identical reference body is well over sixty-four bytes in length for deduplication.\n", t0 + 10),
            # 4. Nested metadata.version (v24 older mtime vs v14 newer mtime)
            _write_skill("gcp_spark", "---\nname: gcp-spark\nmetadata:\n  version: v14\ndescription: Spark v14.\n---\n# v14\n", t0 + 20),
            _write_skill("gcp-spark", "---\nname: gcp-spark\nmetadata:\n  version: v24\ndescription: Spark v24.\n---\n# v24\n", t0),
        ]
        dmgr.save_manifest(manifest)
        dmgr.reindex()

        # Dry run preserves all 8 folders
        self.assertEqual(dmgr.dedupe(dry_run=True), 0)
        self.assertEqual(len(dmgr.load_manifest()), 8)
        for item in manifest:
            self.assertTrue((arch_skills / item["name"] / "SKILL.md").exists())

        # Live dedupe keeps only the 4 newer winners
        self.assertEqual(dmgr.dedupe(dry_run=False), 0)
        kept = {m["name"] for m in dmgr.load_manifest()}
        self.assertEqual(kept, {"scienceskillscommon", "modern-bq", "notes-new", "gcp-spark"})
        for winner in kept:
            self.assertTrue((arch_skills / winner / "SKILL.md").exists())
        for loser in ("science_skills_common", "legacy-bq-copy", "notes-old", "gcp_spark"):
            self.assertFalse((arch_skills / loser).exists())

        idx = json.loads((dedupe_base / "skill_archive" / "search_index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(idx["skills"]), 4)

    def test_sync_runtime_in_place_and_verify_compat_fix(self):
        """sync keeps path-dependent companions in place (pruning SKILL.md only) and verify --compat --fix repairs broken L2 skills."""
        compat_base = Path(self.tmp.name) / "compat_vault"
        compat_base.mkdir(parents=True, exist_ok=True)
        cmgr = SkillVault(base_dir=str(compat_base))
        cmgr.init()

        # 1. Mock active plugin with path-dependent launcher script (..\..\..)
        gh_skill = compat_base / "plugins" / "gh-mock" / "skills" / "gh-mock"
        (gh_skill / "scripts").mkdir(parents=True, exist_ok=True)
        (gh_skill / "SKILL.md").write_text(
            "---\nname: gh-mock\ndescription: Mock GitHub CLI launcher.\n---\n# gh-mock\nRun scripts/gh.cmd.\n",
            encoding="utf-8",
        )
        (gh_skill / "scripts" / "gh.cmd").write_text(
            '@echo off\nfor %%I in ("%~dp0..\\..\\..") do set "PLUGIN_DIR_NAME=%%~nxI"\n',
            encoding="utf-8",
        )

        # Dry run previews runtime-in-place without mutating files
        self.assertEqual(cmgr.sync(dry_run=True), 0)
        self.assertTrue((gh_skill / "SKILL.md").exists())

        # Live sync vaults full skill into L2, prunes ONLY SKILL.md from L1, and keeps scripts/gh.cmd
        self.assertEqual(cmgr.sync(dry_run=False), 0)
        self.assertFalse((gh_skill / "SKILL.md").exists())
        self.assertTrue((gh_skill / "scripts" / "gh.cmd").exists())
        self.assertTrue((compat_base / "skill_archive" / "skills" / "gh-mock" / "SKILL.md").exists())

        m_map = {m["name"]: m for m in cmgr.load_manifest()}
        self.assertEqual(m_map["gh-mock"].get("relocation_mode"), "runtime_in_place")
        self.assertTrue(m_map["gh-mock"].get("runtime_dir"))

        # verify --compat passes cleanly for gh-mock
        self.assertEqual(cmgr.verify(compat=True), 0)

        # 2. Simulate pre-existing broken L2 path-dependent skill whose L1 folder was fully deleted
        (compat_base / "plugins" / "db-mock").mkdir(parents=True, exist_ok=True)
        db_arch = compat_base / "skill_archive" / "skills" / "db-mock"
        (db_arch / "scripts").mkdir(parents=True, exist_ok=True)
        (db_arch / "SKILL.md").write_text(
            "---\nname: db-mock\ndescription: Mock DB tool.\n---\n# db-mock\nRun scripts/run.js.\n",
            encoding="utf-8",
        )
        (db_arch / "scripts" / "run.js").write_text(
            "const path = require('path');\nconst p = path.resolve(__dirname, '../../../.env');\n",
            encoding="utf-8",
        )
        manifest = cmgr.load_manifest()
        manifest.append({
            "name": "db-mock",
            "category": "Cloud SQL",
            "original_path": "plugins/db-mock/skills/db-mock",
            "archived_path": "skill_archive/skills/db-mock",
        })
        cmgr.save_manifest(manifest)
        cmgr.reindex()

        # verify --compat detects db-mock as broken and returns 1
        self.assertEqual(cmgr.verify(compat=True, fix=False), 1)

        # verify --compat --fix materializes scripts/run.js WITHOUT recreating SKILL.md and returns 0
        self.assertEqual(cmgr.verify(compat=True, fix=True), 0)
        db_rt = compat_base / "plugins" / "db-mock" / "skills" / "db-mock"
        self.assertTrue((db_rt / "scripts" / "run.js").exists())
        self.assertFalse((db_rt / "SKILL.md").exists())

        idx = json.loads((compat_base / "skill_archive" / "search_index.json").read_text(encoding="utf-8"))
        idx_map = {s["name"]: s for s in idx["skills"]}
        self.assertEqual(Path(idx_map["db-mock"]["runtime_dir"]).resolve(), db_rt.resolve())

        # uninstall cleanly restores SKILL.md + scripts back to L1
        self.assertEqual(cmgr.uninstall(keep_skill=True), 0)
        self.assertTrue((gh_skill / "SKILL.md").exists())
        self.assertTrue((db_rt / "SKILL.md").exists())
        self.assertTrue((db_rt / "scripts" / "run.js").exists())

    def test_route_stats_and_setup_uninstall_roundtrip(self):
        """Test sandboxed setup -> PreInvocation -> stats -> route -> uninstall cleanup."""
        plugin_target = self.base_dir / "plugins" / "skill-vault"

        # Dry run first must not create plugin directory
        self.assertEqual(
            self.mgr.setup(agent="antigravity", dry_run=True, target_dir=str(plugin_target)),
            0,
        )
        self.assertFalse(plugin_target.exists())

        # Real setup into sandbox
        self.assertEqual(
            self.mgr.setup(agent="antigravity", dry_run=False, target_dir=str(plugin_target)),
            0,
        )
        self.assertTrue((plugin_target / "plugin.json").exists())
        self.assertTrue((plugin_target / "hooks.json").exists())
        hooks_data = json.loads((plugin_target / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("skill-vault-file-trigger", hooks_data)
        self.assertIn("PostToolUse", hooks_data["skill-vault-file-trigger"])
        self.assertTrue((plugin_target / "mcp_config.json").exists())
        self.assertTrue((plugin_target / "scripts" / "hook_runner.py").exists())
        self.assertTrue((plugin_target / "skills" / "skill-vault" / "SKILL.md").exists())
        self.assertLess(
            len((plugin_target / "skills" / "skill-vault" / "SKILL.md").read_text(encoding="utf-8")),
            3000,
        )

        # Test route & stats
        self.assertEqual(self.mgr.route("optimize slow postgres query"), 0)
        self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-stats",
            "invocationNum": 1,
            "lastUserInput": "optimize slow postgres query",
        }))
        self.assertEqual(self.mgr.stats(), 0)

        # Sandboxed Claude setup check
        claude_cfg = self.base_dir / ".claude" / "settings.json"
        self.assertEqual(
            self.mgr.setup(agent="claude", scope="workspace", target_dir=str(claude_cfg)),
            0,
        )
        claude_data = json.loads(claude_cfg.read_text(encoding="utf-8"))
        self.assertIn("skill-vault", claude_data["mcpServers"])
        self.assertIn("UserPromptSubmit", claude_data["hooks"])
        self.assertIn("PostToolUse", claude_data["hooks"])

        # Uninstall restores L2 skills to L1 and cleans plugin + Claude wiring
        self.assertEqual(self.mgr.uninstall(), 0)
        self.assertFalse(plugin_target.exists())
        self.assertTrue((self.skills_dir / "cloud-sql-postgres-monitor" / "SKILL.md").exists())
        claude_after = json.loads(claude_cfg.read_text(encoding="utf-8"))
        self.assertNotIn("skill-vault", claude_after.get("mcpServers", {}))
        self.assertNotIn("UserPromptSubmit", claude_after.get("hooks", {}))
        self.assertNotIn("PostToolUse", claude_after.get("hooks", {}))

    def test_v2_cli_subcommands(self):
        """Test route, recategorize --auto, dedupe --dry-run, and stats via subprocess CLI."""
        cli = [sys.executable, str(SCRIPT_DIR / "skill_vault.py"), "--base-dir", str(self.base_dir)]

        r_route = subprocess.run(
            cli + ["route", "optimize slow postgres query", "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_route.returncode, 0, r_route.stderr)
        route_data = json.loads(r_route.stdout)
        self.assertEqual(route_data["inline"][0]["name"], "cloud-sql-postgres-monitor")

        r_route_file = subprocess.run(
            cli + ["route", "--file", "robot.mjcf", "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_route_file.returncode, 0, r_route_file.stderr)
        route_file_data = json.loads(r_route_file.stdout)
        self.assertEqual(route_file_data["files"], ["robot.mjcf"])
        self.assertEqual(route_file_data["inline"][0]["name"], "mujoco-mjcf-author")

        r_recat = subprocess.run(cli + ["recategorize", "--auto", "--dry-run"], capture_output=True, text=True)
        self.assertEqual(r_recat.returncode, 0, r_recat.stderr)
        self.assertIn("AUTO-RECATEGORIZATION", r_recat.stdout)

        r_dedupe = subprocess.run(cli + ["dedupe", "--dry-run"], capture_output=True, text=True)
        self.assertEqual(r_dedupe.returncode, 0, r_dedupe.stderr)
        self.assertIn("DUPLICATE CHECK", r_dedupe.stdout)

        r_stats = subprocess.run(cli + ["stats", "--json"], capture_output=True, text=True)
        self.assertEqual(r_stats.returncode, 0, r_stats.stderr)
        stats_data = json.loads(r_stats.stdout)
        self.assertIn("total_turns", stats_data)

    def test_node_launchers_and_claude_workspace_isolation(self):
        """Test cross-OS bin/hook.js & bin/mcp.js launchers and workspace isolation for Claude setup."""
        ws_dir = Path(self.tmp.name) / "isolated_claude_ws"
        ws_dir.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "skill_vault.py"), "setup", "--agent", "claude", "--scope", "workspace"],
            cwd=str(ws_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue((ws_dir / ".claude" / "settings.json").exists())
        self.assertTrue((ws_dir / ".claude" / "skill_archive" / "search_index.json").exists())

        if shutil.which("node"):
            repo_root = SCRIPT_DIR.parent
            hook_res = subprocess.run(
                ["node", str(repo_root / "bin" / "hook.js"), "--harness", "antigravity", "--event", "PreInvocation", "--base-dir", str(self.base_dir)],
                input=json.dumps({"hookEventName": "PreInvocation", "conversationId": "conv-node", "lastUserInput": "Optimize slow postgres query"}),
                capture_output=True,
                text=True,
            )
            self.assertEqual(hook_res.returncode, 0, hook_res.stderr)
            self.assertIn("cloud-sql-postgres-monitor", hook_res.stdout)

            mcp_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}) + "\n"
            mcp_res = subprocess.run(
                ["node", str(repo_root / "bin" / "mcp.js"), "--base-dir", str(self.base_dir)],
                input=mcp_req,
                capture_output=True,
                text=True,
            )
            self.assertEqual(mcp_res.returncode, 0, mcp_res.stderr)
            self.assertIn("skill-vault", mcp_res.stdout)

    def test_antigravity_pointer_promotes_to_inline_across_turns(self):
        """PreInvocation promotes previously pointed skill to inline on narrowed follow-up turn."""
        alloydb_peers = [
            ("alloydb-omni-container", "AlloyDB", "Expert in AlloyDB Omni running in a container: start, stop, inspect container logs, and debug container memory leaks."),
            ("alloydb-omni-monitor", "AlloyDB", "Troubleshoot AlloyDB Omni production locks and transactions."),
            ("alloydb-omni-performance", "AlloyDB", "Analyze AlloyDB Omni query performance and execution plans."),
            ("alloydb-omni-health", "AlloyDB", "Audit AlloyDB Omni storage bloat and broken indexes."),
        ]
        for name, cat, desc in alloydb_peers:
            self._add_archived_skill(name, cat, desc)

        # Add unrelated skills so doc_count >= 14 and df("alloydb") / doc_count <= 0.35
        for idx in range(8):
            self._add_archived_skill(
                f"unrelated-stub-{idx}",
                f"Category {idx % 3}",
                f"Unrelated helper utility {idx} for miscellaneous workflows.",
            )
        self.mgr.reindex()

        # Turn 1: broad query -> ambiguous, emits pointers only
        out1 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-promote",
            "invocationNum": 1,
            "initialNumSteps": 1,
            "lastUserInput": "Tell me about AlloyDB",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertIn("injectSteps", out1)
        msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<available_vault_skills>", msg1)
        self.assertNotIn("<skill name=", msg1)

        # Turn 2: repeated vague query -> 0 tokens (no duplicate pointers)
        out2 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-promote",
            "invocationNum": 1,
            "initialNumSteps": 3,
            "lastUserInput": "Tell me more about AlloyDB",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertEqual(out2, {})

        # Turn 3: narrowed query -> promotes alloydb-omni-container to inline without re-emitting pointed peers
        out3 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-promote",
            "invocationNum": 1,
            "initialNumSteps": 5,
            "lastUserInput": "Debug my alloydb-omni-container memory leak",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertIn("injectSteps", out3)
        msg3 = out3["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn('<skill name="alloydb-omni-container"', msg3)
        self.assertNotIn("alloydb-omni-monitor", msg3)
        self.assertNotIn("alloydb-omni-performance", msg3)
        self.assertNotIn("alloydb-omni-health", msg3)

        # Turn 4: already inlined -> 0 tokens (no shadowed siblings leaked)
        out4 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-promote",
            "invocationNum": 1,
            "initialNumSteps": 7,
            "lastUserInput": "Inspect container logs in alloydb-omni-container",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertEqual(out4, {})

        # Turn 5: distinct sibling intent promotes alloydb-omni-monitor to inline
        out5 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-promote",
            "invocationNum": 1,
            "initialNumSteps": 9,
            "lastUserInput": "Now troubleshoot AlloyDB Omni locks and transactions",
            "workspacePaths": [str(self.base_dir)],
        }))
        self.assertIn("injectSteps", out5)
        msg5 = out5["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn('<skill name="alloydb-omni-monitor"', msg5)
        self.assertNotIn("alloydb-omni-performance", msg5)
        self.assertNotIn("alloydb-omni-health", msg5)

        conv_state = skill_router.ConversationState(self.archive_dir, "conv-promote")
        self.assertIn("alloydbomnicontainer", conv_state.get_injected_skills())
        self.assertIn("alloydbomnimonitor", conv_state.get_injected_skills())
        self.assertNotIn("alloydbomnicontainer", conv_state.get_pointed_skills())
        self.assertNotIn("alloydbomnimonitor", conv_state.get_pointed_skills())

    def test_antigravity_mid_turn_file_trigger_handoff_and_dedup(self):
        """Antigravity PostToolUse stages unseen file paths and next PreInvocation injects matched L2 skills."""
        self._add_archived_skill(
            "firebase_security_rules_auditor",
            "Firebase",
            "Audit firestore.rules and Firebase Storage security rules for access control leaks.",
        )
        for idx in range(4):
            self._add_archived_skill(
                f"misc-helper-{idx}",
                f"Misc {idx}",
                f"Miscellaneous helper utility {idx}.",
            )
        self.mgr.reindex()

        # 1. Generic prompt -> 0 tokens
        out1 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-ag",
            "invocationNum": 1,
            "initialNumSteps": 1,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self.assertEqual(out1, {})

        # 2. PostToolUse on firestore.rules -> stages path and returns {} (never overwriteResult)
        post1 = self._run_hook(json.dumps({
            "hookEventName": "PostToolUse",
            "conversationId": "conv-file-ag",
            "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": "C:\\repo\\firestore.rules"}},
        }))
        self.assertEqual(post1, {})

        # 3. Next PreInvocation (same lastUserInput) -> drains staged path and injects Firestore skill
        out2 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-ag",
            "invocationNum": 2,
            "initialNumSteps": 1,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self.assertIn("injectSteps", out2)
        self.assertIn(
            '<skill name="firebase_security_rules_auditor"',
            out2["injectSteps"][0]["systemMessage"]["systemMessage"],
        )

        # 4. Next PreInvocation with no pending paths -> short-circuits to {}
        out3 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-ag",
            "invocationNum": 3,
            "initialNumSteps": 1,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self.assertEqual(out3, {})

        # 5. PostToolUse on generic files -> next PreInvocation returns {} (0 tokens)
        for gpath in ("README.md", "scripts/utils.py"):
            self._run_hook(json.dumps({
                "hookEventName": "PostToolUse",
                "conversationId": "conv-file-ag",
                "toolCall": {"id": "tg", "name": "read_file", "args": {"Path": gpath}},
            }))
        out4 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-ag",
            "invocationNum": 4,
            "initialNumSteps": 1,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self.assertEqual(out4, {})

        # 6. Repeat PostToolUse on already-seen firestore.rules -> returns {}
        self._run_hook(json.dumps({
            "hookEventName": "PostToolUse",
            "conversationId": "conv-file-ag",
            "toolCall": {"id": "t2", "name": "read_file", "args": {"Path": "C:\\repo\\firestore.rules"}},
        }))
        out5 = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-ag",
            "invocationNum": 5,
            "initialNumSteps": 1,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self.assertEqual(out5, {})

        # 7. enable_file_triggers=false disables file triggers cleanly
        self.mgr.manage_config(set_routing=[["enable_file_triggers", "false"]])
        self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-off",
            "invocationNum": 1,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self._run_hook(json.dumps({
            "hookEventName": "PostToolUse",
            "conversationId": "conv-file-off",
            "toolCall": {"id": "toff", "name": "read_file", "args": {"Path": "C:\\repo\\firestore.rules"}},
        }))
        out_off = self._run_hook(json.dumps({
            "hookEventName": "PreInvocation",
            "conversationId": "conv-file-off",
            "invocationNum": 2,
            "lastUserInput": "Fix the bug in this repo",
        }))
        self.assertEqual(out_off, {})

    def test_claude_post_tool_use_and_gemini_after_tool_file_triggers(self):
        """Claude Code PostToolUse and Gemini CLI AfterTool emit direct additionalContext with path dedup."""
        claude_out = self._run_hook(json.dumps({
            "hook_event_name": "PostToolUse",
            "session_id": "claude-ft-1",
            "tool_input": {"file_path": "/repo/robot.mjcf"},
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(claude_out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("mujoco-mjcf-author", claude_out["hookSpecificOutput"]["additionalContext"])

        claude_dup = self._run_hook(json.dumps({
            "hook_event_name": "PostToolUse",
            "session_id": "claude-ft-1",
            "tool_input": {"file_path": "/repo/robot.mjcf"},
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(claude_dup, {})

        claude_gen = self._run_hook(json.dumps({
            "hook_event_name": "PostToolUse",
            "session_id": "claude-ft-1",
            "tool_input": {"file_path": "/repo/README.md"},
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(claude_gen, {})

        gemini_out = self._run_hook(json.dumps({
            "hook_event_name": "AfterTool",
            "session_id": "gem-ft-1",
            "tool_input": {"path": "/repo/robot.mjcf"},
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(gemini_out["hookSpecificOutput"]["hookEventName"], "AfterTool")
        self.assertIn("mujoco-mjcf-author", gemini_out["hookSpecificOutput"]["additionalContext"])

        gemini_dup = self._run_hook(json.dumps({
            "hook_event_name": "AfterTool",
            "session_id": "gem-ft-1",
            "tool_input": {"path": "/repo/robot.mjcf"},
            "cwd": str(self.base_dir),
        }))
        self.assertEqual(gemini_dup, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
