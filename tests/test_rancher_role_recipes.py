from __future__ import annotations

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
MULTICA_DIR = REPO_ROOT / "deploy" / "rancher" / "multica"
_PRIVATE_IP_RE = re.compile(r"\b(?:192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+)\b")


def _parse_route_tools(text: str) -> dict[str, list[str]]:
    routes: dict[str, list[str]] = {}
    current = ""
    in_tools = False
    for raw in text.splitlines():
        m = re.match(r"^\s{6}(/mcp/[a-z]+):\s*$", raw)
        if m:
            current = m.group(1)
            routes[current] = []
            in_tools = False
            continue
        if current and re.match(r"^\s{8}allow_tools:\s*$", raw):
            in_tools = True
            continue
        if current and in_tools:
            item = re.match(r"^\s{10}-\s+([a-z0-9_]+)\s*$", raw)
            if item:
                routes[current].append(item.group(1))
            elif raw.strip():
                in_tools = False
    return routes


class TestRancherRoleRecipes(unittest.TestCase):
    def test_role_mcp_routes_allowlists_and_caps(self) -> None:
        mcp_text = (MULTICA_DIR / "magpie-role-mcp.example.yaml").read_text(encoding="utf-8")
        self.assertIn("default_policy: deny", mcp_text)
        self.assertIn("fencing_enabled: true", mcp_text)
        for key in ("max_tokens:", "max_minutes:", "max_turns:"):
            self.assertIn(key, mcp_text)

        routes = _parse_route_tools(mcp_text)
        self.assertEqual(set(routes.keys()), {"/mcp/reviewer", "/mcp/fixer", "/mcp/planner", "/mcp/gc"})
        for route, tools in routes.items():
            self.assertGreater(len(tools), 0, route)
            self.assertLessEqual(len(tools), 15, route)

        reviewer_tools = set(routes["/mcp/reviewer"])
        self.assertIn("sign_review_attestation", reviewer_tools)
        self.assertNotIn("repo_write_file", reviewer_tools)
        self.assertNotIn("git_commit_push", reviewer_tools)
        self.assertNotIn("pr_merge", reviewer_tools)

        fixer_tools = set(routes["/mcp/fixer"])
        self.assertIn("git_commit_push", fixer_tools)
        self.assertNotIn("sign_review_attestation", fixer_tools)
        self.assertNotIn("pr_merge", fixer_tools)

    def test_split_pods_secret_isolation_and_no_private_ips(self) -> None:
        pods_text = (MULTICA_DIR / "multica-role-pods.example.yaml").read_text(encoding="utf-8")
        mcp_text = (MULTICA_DIR / "magpie-role-mcp.example.yaml").read_text(encoding="utf-8")

        rev_part, fix_part = pods_text.split("name: multica-fixer-runtime", 1)
        self.assertIn("multica-reviewer-secrets", rev_part)
        self.assertIn("review_signing_key", rev_part)
        self.assertIn("/mcp/reviewer", rev_part)
        self.assertIn("GITHUB_APP_SCOPE", rev_part)
        self.assertIn("multica-fixer-secrets", fix_part)
        self.assertNotIn("review_signing_key", fix_part)
        self.assertNotIn("multica-reviewer-secrets", fix_part)
        self.assertNotIn("HOLDOUT_READ_TOKEN", fix_part)
        self.assertIn("/mcp/fixer", fix_part)

        for key in ("DEVKIT_WHEEL_PATH", "SKILL_BUNDLE_CACHE", "HEARTBEAT_FENCING_ENABLED", "MAX_TOKENS", "MAX_MINUTES", "MAX_TURNS"):
            self.assertIn(key, rev_part)
            self.assertIn(key, fix_part)

        for combined in (mcp_text, pods_text):
            self.assertIsNone(_PRIVATE_IP_RE.search(combined))
            self.assertNotIn("txc-link", combined)
            self.assertNotIn("sleepnow.top", combined)


if __name__ == "__main__":
    unittest.main()
