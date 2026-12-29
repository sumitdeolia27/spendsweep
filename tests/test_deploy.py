"""Things in deploy/ that must stay equal to something else in the project."""

from pathlib import Path

ROOT = Path(__file__).parent.parent
K8S = ROOT / "deploy" / "k8s"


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
