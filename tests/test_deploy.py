"""Things in deploy/ that must stay equal to something else in the project."""

import re
from pathlib import Path

from spendsweep import __version__

ROOT = Path(__file__).parent.parent
K8S = ROOT / "deploy" / "k8s"
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def test_cluster_uses_the_lab_settings() -> None:
    assert (K8S / "spendsweep.toml").read_bytes() == (ROOT / "spendsweep.lab.toml").read_bytes()


def test_cronjob_is_the_one_in_the_spec() -> None:
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    appendix = spec[spec.index("\n## Appendix E") :]
    in_spec = appendix.split("```yaml\n")[1].split("```")[0]
    assert (K8S / "cronjob.yaml").read_text(encoding="utf-8") == in_spec


def test_secret_example_has_no_real_values_and_is_not_applied() -> None:
    example = (K8S / "secret.example.yaml").read_text(encoding="utf-8")
    values = [line.split(": ")[1] for line in example.splitlines() if "  AWS_" in line]
    assert values == ["replace-me"] * 3
    listed = (K8S / "kustomization.yaml").read_text(encoding="utf-8").splitlines()
    assert not [line for line in listed if "secret" in line and "#" not in line]


def test_actions_and_images_are_pinned() -> None:
    assert WORKFLOWS
    for file in [*WORKFLOWS, ROOT / "action.yml"]:
        for used in re.findall(r"uses: (\S+)", file.read_text(encoding="utf-8")):
            assert used.startswith("./") or re.search(r"@[0-9a-f]{40}$", used), used
    dockerfile = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    for image in re.findall(r"\S+/\S+:\d\S*|(?:python|node):\S+", dockerfile):
        assert re.search(r"@sha256:[0-9a-f]{64}$", image), image


def test_only_the_nightly_scan_can_sign_in_to_aws() -> None:
    can_sign_in = [f.name for f in WORKFLOWS if "id-token" in f.read_text(encoding="utf-8")]
    assert can_sign_in == ["nightly-scan.yml"]
    text = (ROOT / ".github" / "workflows" / "nightly-scan.yml").read_text(encoding="utf-8")
    assert "scan --redact --notify" in text  # the log is public
    assert "fixer" not in text.lower()


def test_github_is_trusted_by_the_scanner_role_only() -> None:
    roles = (ROOT / "infra" / "roles" / "main.tf").read_text(encoding="utf-8")
    trust = dict(re.findall(r'"aws_iam_role" "(\w+)" {[^}]*policy_document\.(\w+)\.json', roles))
    assert trust == {"scanner": "me_and_github", "fixer": "only_me"}
    assert "StringLike" not in roles  # a wildcard could let other branches in


def test_workflows_never_hold_aws_keys() -> None:
    for file in WORKFLOWS:
        text = file.read_text(encoding="utf-8")
        assert not re.search(r"AWS_(ACCESS|SECRET|SESSION)|aws-access-key", text), file.name
        assert re.search(r"^permissions:\n  contents: read$", text, re.MULTILINE)


def test_documents_match_the_project() -> None:
    """Every link leads to a file, and every `make` command exists."""
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    targets = set(re.findall(r"^([a-z -]+):", makefile, re.MULTILINE))
    known = {name for line in targets for name in line.split()}
    for page in [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]:
        text = page.read_text(encoding="utf-8")
        for link in re.findall(r"\]\(([^)#\s]+)", text):
            assert link.startswith("https://") or (page.parent / link).exists(), (page.name, link)
        used = re.findall(r"(?:^|`)make ([a-z-]+)", text, re.MULTILINE)
        assert set(used) <= known, page.name


def test_the_version_is_in_the_changelog() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.findall(r"^## (\S+),", changelog, re.MULTILINE)[0] == __version__


def test_ci_proves_why_the_wasteful_plan_is_refused() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "bash scripts/plan-test.sh" in text
    assert "make wheel-test" in text
