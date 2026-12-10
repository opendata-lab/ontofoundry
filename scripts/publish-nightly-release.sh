#!/usr/bin/env bash
# Refresh the rolling main pre-release. Immutable v* releases are never touched.
set -euo pipefail

PACKAGE_FILE="${1:?Usage: publish-nightly-release.sh PACKAGE.tar.gz}"
REPO="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
SOURCE_SHA="${GITHUB_SHA:?GITHUB_SHA is required}"
[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid source commit" >&2; exit 1; }
[ -s "$PACKAGE_FILE" ] || { echo "Package is missing or empty" >&2; exit 1; }

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT
ASSET_NAME="ontofoundry-offline-nightly.tar.gz"
cp "$PACKAGE_FILE" "$WORK_DIR/$ASSET_NAME"
(cd "$WORK_DIR" && shasum -a 256 "$ASSET_NAME" > "$ASSET_NAME.sha256")

cat > "$WORK_DIR/release-notes.md" <<EOF
OntoFoundry nightly — 基于 \`main\` 分支自动构建的预发布版本（pre-release），仅供测试使用；正式环境请使用最新稳定版 \`v*\` Release。

源码提交：[${SOURCE_SHA}](https://github.com/${REPO}/commit/${SOURCE_SHA})

下载 [离线安装包](https://github.com/${REPO}/releases/download/nightly/${ASSET_NAME})
及 [SHA-256 校验和](https://github.com/${REPO}/releases/download/nightly/${ASSET_NAME}.sha256)。
离线包包含 linux/amd64 的前端、后端和 PostgreSQL 镜像，解压后按 README.md 安装。
EOF
if [ -n "${DOCKER_NAMESPACE:-}" ]; then
  cat >> "$WORK_DIR/release-notes.md" <<EOF

Docker 镜像（\`main\` 渠道）：
- ${DOCKER_NAMESPACE}/of-backend:main
- ${DOCKER_NAMESPACE}/of-frontend:main
EOF
fi

if gh release view nightly --repo "$REPO" >/dev/null 2>&1; then
  # Validate/build happens before this script; upload must succeed before moving the tag.
  gh release upload nightly "$WORK_DIR/$ASSET_NAME" "$WORK_DIR/$ASSET_NAME.sha256" \
    --repo "$REPO" --clobber
  gh api --method PATCH "repos/$REPO/git/refs/tags/nightly" -f sha="$SOURCE_SHA" -F force=true
  gh release edit nightly --repo "$REPO" --title "OntoFoundry nightly" \
    --notes-file "$WORK_DIR/release-notes.md" --prerelease --latest=false
else
  gh release create nightly "$WORK_DIR/$ASSET_NAME" "$WORK_DIR/$ASSET_NAME.sha256" \
    --repo "$REPO" --target "$SOURCE_SHA" --title "OntoFoundry nightly" \
    --notes-file "$WORK_DIR/release-notes.md" --prerelease --latest=false
fi
