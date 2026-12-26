#!/bin/sh
set -eu
: "${1:?Missing project directory}"
: "${2:?Missing revision order}"
cd -- "$1"
if ! command -v codex >/dev/null 2>&1; then
    echo '请先安装并登录 Codex CLI，或导出返修单后手动修改。' >&2
    exit 1
fi
exec codex exec --skip-git-repo-check --sandbox workspace-write - < "$2"
