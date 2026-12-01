#!/bin/sh
# Create the FrameX analysis environment and write the run-analysis, render-report and
# run-notebook command descriptors for this machine.
#
#   sh scripts/setup-analysis-env.sh [--dry-run | --helper-only] ENV_DIR DESCRIPTOR_OUT_DIR [BASE_PYTHON]
#
# ENV_DIR             the environment to create, outside every workspace
#                     (for example ~/framex-envs/analysis)
# DESCRIPTOR_OUT_DIR  where run-analysis.json, render-report.json and run-notebook.json are written;
#                     register them with: framex-agents command add FILE
# BASE_PYTHON         the interpreter the venv is created from (default: python3)
#
# Default: create the venv, install the pinned packages from PyPI (the operator's one-time
# network use, outside FrameX), install framex_results.py (and render.py and notebook.py when
# present) into it, then write the descriptors.
# --helper-only: the venv exists already; only copy framex_results.py (and render.py, notebook.py) into it
#                and write the descriptors. No package installation, no network.
# --dry-run:     write the descriptors only; nothing is created, installed or executed.
#
# extra_read lists ENV_DIR and the base interpreter's installation prefix (the folder two
# levels above the resolved BASE_PYTHON, for example
# /opt/homebrew/Cellar/python@3.12/3.12.15/Frameworks/Python.framework/Versions/3.12):
# a venv's python is a link into that installation, and the sandbox must read it.
#
# Only the ten packages below are pinned. Their transitive dependencies (python-dateutil,
# pillow, jupyter-client, ...) are resolved by pip at install time and are not pinned;
# record them with "ENV_DIR/bin/python -m pip freeze" after the install.
# ENV_DIR must lie outside this repository (and outside every workspace): a run must not be
# able to change the interpreter or the packages it imports.
set -eu

PINS="pandas==3.0.6 numpy==2.5.3 scipy==1.18.1 statsmodels==0.15.0 scikit-learn==1.9.1 matplotlib==3.11.2
nbclient==0.11.0 nbformat==5.11.1 ipykernel==7.4.0 pyarrow==25.0.1"

usage() {
    echo "usage: sh scripts/setup-analysis-env.sh [--dry-run | --helper-only] ENV_DIR DESCRIPTOR_OUT_DIR [BASE_PYTHON]" >&2
    exit 2
}

MODE=install
case "${1:-}" in
    --dry-run) MODE=dry; shift ;;
    --helper-only) MODE=helper; shift ;;
esac
[ $# -ge 2 ] && [ $# -le 3 ] || usage
ENV_DIR=$1
OUT_DIR=$2
BASE_PYTHON=${3:-python3}

HERE=$(cd "$(dirname "$0")/.." && pwd -P)
HELPER="$HERE/src/framex_agents/analysis/framex_results.py"
RENDER="$HERE/src/framex_agents/analysis/render.py"
NOTEBOOK="$HERE/src/framex_agents/analysis/notebook.py"

case "$ENV_DIR" in
    /*) ;;
    *) ENV_DIR="$(pwd -P)/$ENV_DIR" ;;
esac

# The resolved form of a path whose tail may not exist yet: the nearest existing ancestor
# resolved with pwd -P, plus the remaining components.
resolved() {
    rest=""
    probe=$1
    while [ ! -d "$probe" ]; do
        rest="/$(basename "$probe")$rest"
        probe=$(dirname "$probe")
    done
    echo "$(cd "$probe" && pwd -P)$rest"
}
for root in "$HERE" "$(git -C "$(pwd -P)" rev-parse --show-toplevel 2>/dev/null || true)"; do
    [ -n "$root" ] || continue
    root=$(cd "$root" && pwd -P)
    case "$(resolved "$ENV_DIR")/" in
        "$root"/*)
            echo "setup-analysis-env: $ENV_DIR is inside the repository $root; choose a folder outside it" >&2
            exit 1 ;;
    esac
done
case "$BASE_PYTHON" in
    */*) ;;
    *) BASE_PYTHON=$(command -v "$BASE_PYTHON") || { echo "setup-analysis-env: $BASE_PYTHON not found" >&2; exit 1; } ;;
esac
BASE_PREFIX=$(dirname "$(dirname "$(readlink -f "$BASE_PYTHON")")")

if [ "$MODE" = install ]; then
    "$BASE_PYTHON" -m venv "$ENV_DIR"
    # shellcheck disable=SC2086
    "$ENV_DIR/bin/python" -m pip install --disable-pip-version-check $PINS
fi
[ -d "$ENV_DIR" ] && ENV_DIR=$(cd "$ENV_DIR" && pwd -P)
if [ "$MODE" != dry ]; then
    [ -x "$ENV_DIR/bin/python" ] || { echo "setup-analysis-env: $ENV_DIR/bin/python is missing" >&2; exit 1; }
    SITE=$("$ENV_DIR/bin/python" -I -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
    cp "$HELPER" "$SITE/framex_results.py"
    if [ -f "$RENDER" ]; then
        mkdir -p "$ENV_DIR/share/framex"
        cp "$RENDER" "$ENV_DIR/share/framex/render.py"
    fi
    if [ -f "$NOTEBOOK" ]; then
        mkdir -p "$ENV_DIR/share/framex"
        cp "$NOTEBOOK" "$ENV_DIR/share/framex/notebook.py"
    fi
fi

mkdir -p -- "$OUT_DIR"
python3 -I - "$ENV_DIR" "$BASE_PREFIX" "$OUT_DIR" <<'PY'
import json
from pathlib import Path
import sys

env, base, out = sys.argv[1:4]
common = {"version": "framex-agents-command-1", "program": f"{env}/bin/python",
          "path": f"{env}/bin:/usr/bin:/bin:/usr/sbin:/sbin", "extra_read": [env, base], "output_bytes": 65536}
run = {"name": "run-analysis",
       "description": ("Run a workspace analysis script (scripts/*.py) with the analysis environment's Python "
                       "(pandas, statsmodels, scikit-learn, matplotlib; framex_results helper). explore cannot "
                       "read data/holdout; confirm can. Results go to results/*.json, figures to "
                       "figures/<id>.png with figures/<id>.txt. import framex_results before matplotlib: it sets "
                       "MPLBACKEND=Agg. Written for this machine by scripts/setup-analysis-env.sh."),
       "argv": ["-I", "{script}", "--mode", "{mode}"],
       "arguments": {"script": {"kind": "path", "suffix": [".py"], "exists": True},
                     "mode": {"kind": "enum", "values": ["explore", "confirm"]}},
       "variants": {"argument": "mode", "values": {"explore": {"deny_read": ["data/holdout"]}, "confirm": {}}},
       "runs_workspace_code": True, "timeout_seconds": 300}
render = {"name": "render-report",
          "description": ("Render a report source (*.src.md) into *.report.md (locale de-CH, de-DE or en): every number "
                          "comes from results/*.json or an explicit {{lit:value|reason}}; writes "
                          "<output>.provenance.json beside it. A required *.report.md is complete only when this "
                          "command rendered it in the task from the current source and results of successful "
                          "run-analysis or run-notebook runs. Executes no workspace code. Written for this machine by "
                          "scripts/setup-analysis-env.sh."),
          "argv": ["-I", f"{env}/share/framex/render.py", "{source}", "{output}", "--locale", "{locale}"],
          "arguments": {"source": {"kind": "path", "suffix": [".src.md"], "exists": True},
                        "output": {"kind": "path", "suffix": [".report.md"]},
                        "locale": {"kind": "enum", "values": ["de-CH", "de-DE", "en"]}},
          "runs_workspace_code": False, "timeout_seconds": 120}
notebook = {"name": "run-notebook",
            "description": ("Execute a workspace notebook (*.ipynb) with the analysis environment's ipykernel and write the "
                            "executed copy to {output}. The kernel uses unix sockets in the run's temporary folder "
                            "(ipc_sockets); cells cannot open TCP or other sockets, child-process output is not captured, and "
                            "workspace modules are not importable (-I). Cells run from the workspace root; any cell error "
                            "(also raises-exception) stops the run and nothing is written. Written for this machine by "
                            "scripts/setup-analysis-env.sh."),
            "argv": ["-I", f"{env}/share/framex/notebook.py", "{notebook}", "{output}"],
            "arguments": {"notebook": {"kind": "path", "suffix": [".ipynb"], "exists": True},
                          "output": {"kind": "path", "suffix": [".ipynb"]}},
            "runs_workspace_code": True, "timeout_seconds": 300, "ipc_sockets": True}
for value in (run, render, notebook):
    value = {**common, **value}
    order = ["version", "name", "description", "program", "argv", "arguments", "variants", "runs_workspace_code",
             "timeout_seconds", "output_bytes", "path", "extra_read", "ipc_sockets"]
    value = {key: value[key] for key in order if key in value}
    Path(out, value["name"] + ".json").write_text(json.dumps(value, indent=2) + "\n")
PY
echo "analysis environment: $ENV_DIR"
echo "descriptors: $OUT_DIR/run-analysis.json $OUT_DIR/render-report.json $OUT_DIR/run-notebook.json"
