# 发布渠道分离（稳定版 latest 与 main nightly）

参考实现：[opendataworks#578](https://github.com/opendata-lab/opendataworks/pull/578)。

## 用例与验收锚点

1. **无 tag 拉取默认稳定镜像**：`docker pull <ns>/<image>` 获取最新稳定版而非 `main` 构建。
   - 锚点：`main` 推送仅生成 Docker `main`（及短 `sha`）标签，不含 `latest`；`vX.Y.Z` 标签推送通过 `flavor: latest=auto` 生成 `X.Y.Z`、`X.Y`、`latest`。
2. **GitHub `Latest` 标记停留在最新 `v*` Release**：无论 `main` 推送多频繁，`Latest` 徽章不被覆盖。
   - 锚点：滚动发布改用 `nightly` 标签并显式标记 `--prerelease --latest=false`；`v*` 发布显式标记 `--latest`（合并后由维护者在线核验）。
3. **测试人员获取当前 `main` 构建**：通过 Docker `:main` 与 `nightly` Pre-release 离线包验证最新开发构建。
   - 锚点：`scripts/publish-nightly-release.sh` 发布 `ontofoundry-offline-nightly.tar.gz` 并指向 `:main` 镜像。

## 非目标

- 不新增 CI 版本校验作业。
- 不重新打标或编辑既有 `v*` Release；不在工作流内自动删除旧 `latest` Release（合并后由维护者手动清理）。
- 不重构无关工作流步骤。

## 变更方案

- `.github/workflows/ci.yml`：
  - `images` 作业将 `docker/metadata-action@v5` 改为 `flavor: latest=auto`，移除 `type=raw,value=latest,enable={{is_default_branch}}`。
  - `offline-package` 作业中 `main` 推送改调 `scripts/publish-nightly-release.sh`；`v*` 标签分支创建或更新 Release 时显式传 `--latest`。
- `scripts/publish-nightly-release.sh`（原 `publish-latest-release.sh`）：
  - 改为维护 `nightly` Pre-release（标题 `OntoFoundry nightly`、附件 `ontofoundry-offline-nightly.tar.gz`、`--prerelease --latest=false`），保留「先上传附件成功再移动 tag」的安全顺序，并在正文中引导生产使用 `v*` 稳定版、测试镜像使用 `:main`。
- `apps/api/tests/test_nightly_release_script.py`：同步脚本名、附件名及 `--prerelease`/`--latest=false` 断言。
- `README.md` / `README.en.md`：默认离线包示例改为最新稳定版 `ontofoundry-offline.tar.gz`，补充稳定版与 `nightly` 渠道说明。
