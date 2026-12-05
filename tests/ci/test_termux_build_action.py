"""Replay the retained Termux composite in the read-only commit build mode."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.ci import workflow_steps
from tests.ci.desktop_release_roles import gate, load

ROOT = Path(__file__).resolve().parents[2]
COMMIT_TAG = "commit.20261026T180000Z-v0.33.0"


@pytest.mark.parametrize("legacy_script", [False, True])
def test_build_termux_deb_action_never_saves_caches_or_pushes_ghcr_in_commit_mode(tmp_path, legacy_script):
    """The shared Termux composite action respects save-caches=false and falls back to the pinned base on GHCR miss."""
    from pm.lock import termux_docker_digest

    action = load(ROOT / ".github/actions/build-termux-deb/action.yml")
    steps = action["runs"]["steps"]
    save_steps = [s for s in steps if str(s.get("uses", "")).startswith("actions/cache/save")]
    assert len(save_steps) == 2
    for step in save_steps:
        assert not gate(step["if"], {"save-caches": "false"}, {}, job_if=False), step["name"]
        assert gate(step["if"], {"save-caches": "true"}, {}, job_if=False), step["name"]

    push_step = next(s for s in steps if s.get("id") == "builder_image_push")
    local_step = next(s for s in steps if s.get("id") == "builder_image_local")
    wheelhouse_step = next(s for s in steps if s.get("name") == "Build the wheelhouse")
    assert not gate(push_step["if"], {"push-builder-image": "false"}, {}, job_if=False)
    assert gate(push_step["if"], {"push-builder-image": "true"}, {}, job_if=False)
    assert gate(local_step["if"], {"push-builder-image": "false"}, {}, job_if=False)
    assert not gate(local_step["if"], {"push-builder-image": "true"}, {}, job_if=False)
    assert "GITHUB_TOKEN" not in (local_step.get("env") or {})

    # Replay builder_image_local -> Build the wheelhouse (real termux_build.sh) on a GHCR miss
    # for both current and pre-PR checkouts, verifying docker pull + RepoDigests inspection succeed.
    repo = tmp_path / "repo"
    scripts_dir = repo / "scripts/termux"
    scripts_dir.mkdir(parents=True)
    for name in ("termux-builder.Dockerfile", "termux_build.sh", "build_config.sh", "deb_version.py"):
        shutil.copy2(ROOT / "scripts/termux" / name, scripts_dir / name)
    if legacy_script:
        (scripts_dir / "build_builder_image.sh").write_text("#!/usr/bin/env bash\necho 'legacy script should not run' >&2; exit 88\n", encoding="utf-8")
    else:
        shutil.copy2(ROOT / "scripts/termux/build_builder_image.sh", scripts_dir / "build_builder_image.sh")
    shutil.copytree(ROOT / "pm", repo / "pm", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "scripts/bundles").mkdir(parents=True, exist_ok=True)
    (repo / "scripts/bundles/payload.py").write_text(
        "from pathlib import Path\n"
        "def snapshot(repo, ref, dest):\n"
        "    dest.mkdir(parents=True, exist_ok=True)\n"
        "    (dest / 'pyproject.toml').write_text('[project]\\nname=\"x\"\\nversion=\"0.33.0\"\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (scripts_dir / "wheelhouse_cache.py").write_text(
        "import os, sys\n"
        "with open(os.environ['CACHE_LOG'], 'a', encoding='utf-8') as f: f.write(' '.join(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    (repo / "termux-build/payload/python/data/data/com.termux/files/usr/bin").mkdir(parents=True)
    (repo / "termux-build/payload/python/data/data/com.termux/files/usr/bin/python3.14").write_text("", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nname="x"\nversion="0.33.0"\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@e"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    subprocess.run(["git", "add", "pyproject.toml"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "python3").symlink_to(sys.executable)
    uname_stub = tools / "uname"
    uname_stub.write_text("#!/usr/bin/env bash\necho aarch64\n", encoding="utf-8")
    uname_stub.chmod(0o755)
    docker_log = tmp_path / "docker.log"
    cache_log = tmp_path / "cache.log"
    expected_base = f"termux/termux-docker@{termux_docker_digest()}"
    docker_stub = tools / "docker"
    docker_stub.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$*\" >> \"$DOCKER_LOG\"\n"
        "case \"$1\" in\n"
        "  manifest) exit 1 ;;\n"
        "  pull)\n"
        "    [[ \"$2\" == *@sha256:* ]] || { echo \"cannot pull local image $2\" >&2; exit 1; }\n"
        "    exit 0 ;;\n"
        "  image)\n"
        "    # Only registry-pulled digest images carry RepoDigests[0].\n"
        "    img=\"${@: -1}\"\n"
        "    [[ \"$img\" == *@sha256:* ]] || { echo \"no RepoDigests for $img\" >&2; exit 1; }\n"
        "    printf '%s\\n' \"$img\"\n"
        "    exit 0 ;;\n"
        "  build|login|push) echo \"FORBIDDEN docker $1\" >&2; exit 99 ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)
    base_env = {"DOCKER_LOG": str(docker_log), "CACHE_LOG": str(cache_log),
                "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
    out = workflow_steps.outputs(
        {**local_step, "env": {**local_step.get("env", {}), **base_env}},
        {"github": {"repository_owner": "NousResearch"}},
        cwd=repo,
    )
    assert out["image"] == expected_base, out

    # Now feed builder_image_local's output straight into Build the wheelhouse (commit mode).
    wh_ctx = {
        "inputs": {"build-mode": "commit"},
        "steps": {"builder_image_push": {"outputs": {}}, "builder_image_local": {"outputs": {"image": out["image"]}}},
    }
    wh_env = {
        **wheelhouse_step.get("env", {}), **base_env,
        "HERMES_PAYLOAD_TAG": COMMIT_TAG,
        "HERMES_BUILD_COMMIT": head_sha,
        "HERMES_RELEASE_COMMIT": head_sha,
        "LEGACY_COMMIT_BUILD": "true" if legacy_script else "false",
    }
    workflow_steps.outputs({**wheelhouse_step, "env": wh_env}, wh_ctx, cwd=repo)

    calls = docker_log.read_text(encoding="utf-8").splitlines()
    assert f"pull {expected_base}" in calls, calls
    assert any(c.startswith("image inspect ") and expected_base in c for c in calls), calls
    assert not any(c.startswith(("build ", "login ", "push ")) for c in calls), calls
    assert expected_base in cache_log.read_text(encoding="utf-8")
