"""Tests for Flight Radar, Radar Cache, GitHub Ops, Multica KB mirror, Harness detection & CLI v2."""
from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ai_devkit import __version__, github_ops, multica, multica_kb, radar, radar_cache
from ai_devkit.cli import main as cli_main
from ai_devkit.config import DevKitConfig


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


class RadarGithubOpsAndKbTests(unittest.TestCase):
    def test_version_is_2_2_2_and_cli_exposes_new_commands(self):
        self.assertEqual(__version__, "2.8.2")
        pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "2.8.2"', pyproject)
        with self.assertRaises(SystemExit) as ctx:
            cli_main(["--version"])
        self.assertEqual(ctx.exception.code, 0)

    def test_radar_sections_overlaps_and_banner_formatting(self):
        open_mrs = [
            {"iid": 1, "source_branch": "feat/a", "has_conflicts": True, "head_pipeline": {"status": "failed"}},
            {"iid": 2, "source_branch": "feat/b", "draft": False, "head_pipeline": {"status": "success"}},
        ]
        merged = {"feat/old": {"iid": 9}}
        wts = [
            {"path": "/tmp/main", "branch": "main", "is_primary": True, "dirty": 0, "ahead": 0},
            {"path": "/tmp/old", "branch": "feat/old", "is_primary": False, "dirty": 0, "ahead": 0},
            {"path": "/tmp/wip", "branch": "feat/wip", "is_primary": False, "dirty": 1, "ahead": 1},
        ]
        sections = radar.classify_radar_sections(open_mrs, merged, wts)
        self.assertEqual([m["iid"] for m in sections["blocked"]], [1])
        self.assertEqual([m["iid"] for m in sections["ready_not_merged"]], [2])
        self.assertEqual([w["branch"] for w in sections["gc_candidates"]], ["feat/old"])
        self.assertEqual([w["branch"] for w in sections["local_wip"]], ["feat/wip"])

        overlaps = radar.detect_file_overlaps(
            [
                {"label": "wt:a", "files": ["src/x.py", "src/y.py"]},
                {"label": "wt:b", "files": ["src/y.py", "src/z.py"]},
            ]
        )
        self.assertEqual(overlaps, [{"file": "src/y.py", "owners": ["wt:a", "wt:b"]}])

        banner = radar_cache.format_red_alert_banner(
            {"forge": "github", "blocked_mrs": [{"iid": 3, "reason": "冲突"}], "merged_zombies": []}
        )
        self.assertIn("#3(冲突)", banner)

    def test_github_ops_label_loading_and_runner_install_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gh_dir = root / ".github"
            gh_dir.mkdir()
            (gh_dir / "labels.yml").write_text(
                '- name: "tier:1"\n  color: "0E8A16"\n  description: "Low risk"\n',
                encoding="utf-8",
            )
            cfg = DevKitConfig(repo_root=root, github_labels_path=".github/labels.yml")
            specs = github_ops.load_label_specs(cfg)
            self.assertEqual(specs, [{"name": "tier:1", "color": "0E8A16", "description": "Low risk"}])

        os_tag, arch_tag = github_ops.detect_runner_platform("Linux", "x86_64")
        self.assertEqual((os_tag, arch_tag), ("linux", "x64"))
        guide = github_ops.render_install_guide("acme/demo", os_tag, arch_tag)
        self.assertIn("https://github.com/acme/demo", guide)

        class _FakeClient:
            repo = "acme/demo"

            def __init__(self):
                self.paths: list[str] = []

            def req(self, method: str, path: str):
                self.paths.append(path)
                if path.endswith("/runners"):
                    return {"runners": [{"name": "r1", "status": "online", "busy": False, "os": "Linux", "labels": [{"name": "self-hosted"}]}]}
                if path.endswith("/variables/CUSTOM_RUNNER"):
                    return {"value": "self-hosted"}
                raise KeyError(path)

        client = _FakeClient()
        status = github_ops.fetch_runner_status(client, default_runner="ubuntu-latest", var_name="CUSTOM_RUNNER")
        self.assertEqual(status["runner_var"], "CUSTOM_RUNNER")
        self.assertEqual(status["effective_runs_on"], "self-hosted")
        self.assertEqual(status["online_runners"], 1)
        self.assertIn("repos/acme/demo/actions/variables/CUSTOM_RUNNER", client.paths)

    def test_multica_kb_mirror_dry_run_and_harness_detection(self):
        self.assertEqual(multica.detect_worktree_harness(Path("/tmp/.t3/worktrees/abc"), env={}), "t3-code")
        self.assertEqual(multica.detect_worktree_harness(Path("/tmp/codex-wt"), env={}), "codex")
        self.assertEqual(multica.detect_worktree_harness(Path("/tmp/orca-wt"), env={}), "orca")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "ARCH.md").write_text("# Arch\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                project_slug="acme/demo",
                multica_kb_mirrors=[{"folder_id": "f1", "paths": ["docs/*.md"]}],
            )
            res = multica_kb.sync_git_docs_to_multica(cfg, dry_run=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["synced"], [{"path": "docs/ARCH.md", "folder_id": "f1", "action": "would_sync"}])
            rendered = multica_kb.render_mirror_document(cfg, "docs/ARCH.md", "# Arch\n")
            self.assertIn(multica_kb.MIRROR_MARKER_PREFIX, rendered)

    def test_multica_kb_017_patch_and_folder_autocreate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs" / "ARCH.md").write_text("# Arch v2\n", encoding="utf-8")
            cfg = DevKitConfig(
                repo_root=root,
                project_slug="acme/demo",
                multica_kb_mirrors=[{"folder_title": "Arch", "paths": ["docs/*.md"]}],
            )
            calls: list[tuple[str, str, dict]] = []
            env = {
                "AI_DEVKIT_MULTICA_URL": "https://mc.example",
                "AI_DEVKIT_MULTICA_WORKSPACE_ID": "ws-1",
                "AI_DEVKIT_MULTICA_TOKEN": "tok",
            }
            existing_body = multica_kb.render_mirror_document(cfg, "docs/ARCH.md", "# Arch v1\n")

            def _fake_mc(url, tok, ws, method, path, body=None):
                calls.append((method, path, body or {}))
                if method == "GET" and path == "/api/docs":
                    return {"docs": [{"id": "d1", "title": "ARCH", "folder_id": "f-new", "revision": 3}], "folders": []}
                if method == "POST" and path == "/api/doc-folders":
                    return {"id": "f-new", "title": body["title"], "parent_id": ""}
                if method == "GET" and path == "/api/docs/d1":
                    return {"id": "d1", "title": "ARCH", "folder_id": "f-new", "revision": 3, "content": existing_body}
                if method == "PATCH" and path == "/api/docs/d1":
                    return {"id": "d1", "revision": 4}
                return {}

            with mock.patch.object(multica_kb, "multica_request", side_effect=_fake_mc):
                res = multica_kb.sync_git_docs_to_multica(cfg, env=env)
            self.assertEqual(res["synced"], [{"path": "docs/ARCH.md", "action": "updated"}])
            methods = [(m, p) for m, p, _ in calls]
            self.assertIn(("POST", "/api/doc-folders"), methods)
            self.assertIn(("PATCH", "/api/docs/d1"), methods)
            patch_body = next(b for m, p, b in calls if m == "PATCH")
            self.assertEqual(patch_body["base_revision"], 3)


if __name__ == "__main__":
    unittest.main()
