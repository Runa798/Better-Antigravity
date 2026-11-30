#!/usr/bin/env sh
# SPDX-License-Identifier: AGPL-3.0-or-later
set -eu

REPO_URL="${BETTER_AGY_REPO_URL:-https://github.com/Runa798/Better-Antigravity.git}"
REPO_REF="${BETTER_AGY_REF:-main}"
INSTALL_DIR="${BETTER_AGY_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/better-antigravity}"

py_bin="${BETTER_AGY_PYTHON:-}"
if [ -z "$py_bin" ]; then
  py_bin=$(command -v python3 || true)
fi
if [ -z "$py_bin" ]; then
  printf 'better-antigravity: python3 (>=3.10) is required\n' >&2
  exit 127
fi

repo_dir=""
bootstrap_checkout=""
if [ -n "${0:-}" ] && [ -f "$0" ]; then
  script_dir=$("$py_bin" -S -c 'import os,sys; print(os.path.dirname(os.path.realpath(sys.argv[1])))' "$0")
  if [ -f "$script_dir/install.py" ] && [ -f "$script_dir/statusline/statusline.js" ]; then
    repo_dir="$script_dir"
  fi
fi

if [ -z "$repo_dir" ]; then
  if ! command -v git >/dev/null 2>&1; then
    printf 'better-antigravity: git is required for remote installation\n' >&2
    exit 127
  fi
  if [ -d "$INSTALL_DIR/.git" ]; then
    git -C "$INSTALL_DIR" pull --ff-only
  elif [ -e "$INSTALL_DIR" ]; then
    printf 'better-antigravity: target path exists and is not a git checkout: %s\n' "$INSTALL_DIR" >&2
    exit 2
  else
    mkdir -p "$(dirname "$INSTALL_DIR")"
    git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" "$INSTALL_DIR"
    : > "$INSTALL_DIR/.better-agy-bootstrap"
  fi
  repo_dir="$INSTALL_DIR"
  if [ -f "$repo_dir/.better-agy-bootstrap" ]; then
    bootstrap_checkout="$repo_dir"
  fi
fi

want_preset=1
want_wrapper=1
for arg in "$@"; do
  case "$arg" in
    --preset|--preset=*|--no-preset)
      want_preset=0
      ;;
    --with-shell-wrapper|--no-shell-wrapper)
      want_wrapper=0
      ;;
  esac
done

set -- ${1+"$@"}
if [ -n "$bootstrap_checkout" ]; then
  set -- --bootstrap-checkout "$bootstrap_checkout" "$@"
fi
if [ "$want_wrapper" -eq 1 ]; then
  set -- --with-shell-wrapper "$@"
fi
if [ "$want_preset" -eq 1 ]; then
  set -- --preset inline-scroll "$@"
fi

exec "$py_bin" -B "$repo_dir/install.py" install ${1+"$@"}
