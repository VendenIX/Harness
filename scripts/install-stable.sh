#!/usr/bin/env bash
# Install a frozen copy of Harness, built from a commit, as the `harness` every project uses.
# The development checkout stays editable in the `harness` env; projects' hooks call the
# stable copy, so editing Harness never runs half-written code in other projects.
#
#   scripts/install-stable.sh [<rev>]     # default: HEAD (never the uncommitted working tree)
set -euo pipefail

REV="${1:-HEAD}"
ENV_NAME="harness-stable"
CONDA="${CONDA_EXE:-$HOME/miniconda3/bin/conda}"
ENV_DIR="$HOME/miniconda3/envs/$ENV_NAME"
LINK="$HOME/.local/bin/harness"
REPO="$(cd "$(dirname "$0")/.." && pwd)"

SHA="$(git -C "$REPO" rev-parse --verify "$REV^{commit}")"
if [ ! -x "$ENV_DIR/bin/python" ]; then
    "$CONDA" create -y -q -n "$ENV_NAME" python=3.12
fi

SRC="$(mktemp -d)"
trap 'rm -rf "$SRC"' EXIT
git -C "$REPO" archive "$SHA" | tar -x -C "$SRC"
"$ENV_DIR/bin/pip" install -q --upgrade --force-reinstall --no-deps "$SRC"
"$ENV_DIR/bin/pip" install -q "$SRC"            # dependencies, if any are missing
echo "$SHA" > "$ENV_DIR/HARNESS_COMMIT"

mkdir -p "$(dirname "$LINK")"
ln -sfn "$ENV_DIR/bin/harness" "$LINK"
echo "harness-stable: $(git -C "$REPO" log -1 --format='%h %s' "$SHA")"
echo "$LINK -> $(readlink "$LINK")"
