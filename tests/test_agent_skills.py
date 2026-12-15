"""The shipped agent skills are contracts, not prose.

Each `skills/*/SKILL.md` is loaded by a coding agent that will copy its examples literally, so the
frontmatter must stay parseable and the YAML in each file must pass the same validator the service
uses. A schema change that leaves a skill behind is caught here instead of by a user whose first
attempt fails.
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"

EXPECTED = {
    "clearflight-workflow",
    "clearflight-component-template",
    "clearflight-policy",
    "clearflight-evidence-template",
    "clearflight-python-script",
}


def _text(skill: str) -> str:
    return (SKILLS / skill / "SKILL.md").read_text(encoding="utf-8")


def _front(text: str) -> dict:
    match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if match is None:
        raise AssertionError("SKILL.md has no YAML frontmatter")
    return yaml.safe_load(match.group(1))


def _yaml_block(text: str, marker: str = "") -> dict:
    blocks = [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", text, re.S)]
    if marker:
        blocks = [b for b in blocks if marker in str(b)]
    if not blocks:
        raise AssertionError(f"SKILL.md carries no YAML example matching {marker!r}")
    return blocks[0]


class TestAgentSkills(unittest.TestCase):
    def test_every_skill_has_matching_frontmatter(self):
        found = {p.name for p in SKILLS.iterdir() if p.is_dir()}
        self.assertEqual(EXPECTED, found)
        for name in sorted(EXPECTED):
            meta = _front(_text(name))
            self.assertEqual(name, meta.get("name"))
            self.assertGreaterEqual(len(meta.get("description") or ""), 60,
                                    f"{name}: the description is what the agent matches on")

    def test_skills_follow_the_repository_language_rule(self):
        for name in sorted(EXPECTED):
            text = _text(name)
            self.assertIsNone(re.search(r"[\u4e00-\u9fff]", text), name)

    def test_workflow_example_validates(self):
        from clearflight.services.workflows import WorkflowService

        result = WorkflowService().validate_text(yaml.safe_dump(
            _yaml_block(_text("clearflight-workflow")), sort_keys=False))
        self.assertTrue(result["valid"], result["errors"])

    def test_python_script_example_validates(self):
        from clearflight.services.workflows import WorkflowService

        result = WorkflowService().validate_text(yaml.safe_dump(
            _yaml_block(_text("clearflight-python-script"), "stages"), sort_keys=False))
        self.assertTrue(result["valid"], result["errors"])

    def test_python_script_skill_lists_every_public_sdk_name(self):
        """The SDK is copied into the run; if a name is added there and not documented here,
        a coding agent following the skill cannot know it exists."""
        import ast

        sdk = ROOT / "clearflight" / "runtime" / "_clearflight_sdk.py"
        tree = ast.parse(sdk.read_text(encoding="utf-8"))
        names = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
        public = sorted(n for n in names if not n.startswith("_"))
        text = _text("clearflight-python-script")
        missing = [n for n in public if f"clearflight.{n}" not in text]
        self.assertEqual(
            missing, [],
            "The python script skill omits public SDK names: " + ", ".join(missing))

    def test_component_template_example_validates(self):
        from clearflight.services.component_templates import validate_fields

        fields = validate_fields(_yaml_block(_text("clearflight-component-template"))["fields"])
        self.assertTrue(fields)
        for field in fields:
            if field["type"] in ("select", "radio", "multiselect"):
                self.assertTrue(field["options"], field["key"])

    def test_policy_example_lints(self):
        from clearflight.services.policy import lint_rules

        rules = _yaml_block(_text("clearflight-policy"))["rules"]
        self.assertEqual([], lint_rules(rules))

    def test_evidence_template_example_validates(self):
        from clearflight.services.ledger_templates import validate_schema

        doc = _yaml_block(_text("clearflight-evidence-template"))
        sections, fields = validate_schema(doc["sections"], doc["fields"])
        self.assertTrue(sections)
        self.assertTrue(fields)


if __name__ == "__main__":
    unittest.main()
