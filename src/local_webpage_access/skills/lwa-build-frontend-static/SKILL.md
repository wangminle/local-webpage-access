---
name: lwa-build-frontend-static
description: >-
  Build React, Vue, Vite, Next.js static exports, and other frontend SPAs into assets that lwa can serve through the shared static gateway. Use when a frontend-static project has no public or dist output, the build output is stale, or a path alias shows a blank page because the SPA base path is wrong.
---

# lwa-build-frontend-static

> 把前端 SPA（React/Vue/Vite/Next 静态导出）构建为静态产物，交由共享静态网关托管。

## 何时触发

- 识别为 `frontend-static`（含 `package.json` 且有 `build` 脚本）。
- 用户或 daemon 要求托管前端项目，但 `apps/<id>/current/public/`（或 `dist/`）不存在或过期。

## 输入

1. `package.json`（`scripts.build`、`scripts.install`、依赖列表）。
2. 前端配置：`vite.config.*`、`next.config.*`、`angular.json` 等（确认输出目录）。
3. 初始 `local-web.json`。

## 输出

- 修改 `local-web.json`：
  - `kind` = `node`
  - `runtime` = `shared-static`
  - `servingMode` = `shared-static`（`frontend-static` 只是口头分类，不能写入该字段）
  - `entry.build` = 构建命令（如 `npm run build`）
  - `entry.install` = 安装命令（如 `npm ci`）
  - `entry.buildOutputDir` = 构建产物相对目录（如 `dist`）。托管根仍是 `static.root`（默认 `public`），由 `lwa` 在构建后同步，不要把 `dist` 直接写成 `static.root`。
- 不直接执行构建（由 `lwa rebuild` 在隔离环境执行）。

## 可修改文件

- `apps/<id>/local-web.json`。

## 禁止事项

- 不直接运行 `npm install`/`npm run build`（只产出**计划**，执行由 `lwa` 完成）。
- 不修改 `package.json` 的依赖（除非为修正明显错误，并在诊断中说明）。
- 不在容器中构建（V1 前端走宿主构建 + 共享静态网关，节省资源）。
- `lwa rebuild` 因破坏性历史钩子被拒（HTTP 409 `destructive_build_hooks`，issue #141）时不绕过：建议把 `buildHooks` 里 `rm -rf` 前端产物目录的命令改为只清临时目录（产物拷贝由模板完成）；确需保留旧行为须经用户确认后 `lwa rebuild <id> --force`（会记事件），不得擅改 manifest 删钩子了事。

## 处理流程

1. 读取 `package.json`，确认 `build` 脚本存在。
2. 从配置文件推断输出目录：
   - Vite 默认 `dist`
   - CRA 默认 `build`
   - Next 静态导出 `out`
3. 设定 `entry.install`：按锁文件选择——`package-lock.json`→`npm ci`、
   `pnpm-lock.yaml`→`corepack enable && pnpm install --frozen-lockfile`（BUG-966：
   无 `packageManager` 声明时旧锁按 `lockfileVersion` 精确钉版——5.0~5.3 钉
   pnpm 6（`corepack enable && corepack pnpm@6.35.1 install --frozen-lockfile`）、
   5.4 钉 pnpm 7（7.33.7）、6.0 钉 pnpm 8（8.15.9），>=9 不钉；声明了
   `pnpm@X` 则钉声明版 `corepack enable && corepack pnpm@X install --frozen-lockfile`；
   BUG-984：钉版保留 `corepack enable &&` 前缀以生成 pnpm shim，下游裸
   `pnpm run build` 才不会 127）、
   `yarn.lock`→`corepack enable && yarn install --frozen-lockfile`、
   `bun.lock`/`bun.lockb`→`bun install --frozen-lockfile`、无锁文件→`npm install`。
   monorepo/workspace 在仓库根安装；独立前端子目录用自己的锁文件，不被仓库根
   遗留的 `package-lock.json` 覆盖（pnpm/yarn 项目写 `npm ci` 会直接失败）。
4. 设定 `entry.build` 为 `package.json` 的 `scripts.build`。
5. 设定 `entry.buildOutputDir` 为输出目录相对路径。不要改 `static.root`。
6. 写回 `local-web.json`。

## 示例

Vite + React 项目：

```json
{
  "kind": "node",
  "runtime": "shared-static",
  "servingMode": "shared-static",
  "entry": {
    "install": "npm ci",
    "build": "npm run build",
    "start": null,
    "buildOutputDir": "dist"
  }
}
```

## IMP-023 / IMP-055：路径别名下的 SPA 资源 base

若该前端实例会配置**路径别名**（经网关别名入口访问，如已授权私网后的 `https://<LAN-IP>:8443/<alias>/` 或本机回环入口；新工作区默认仅本机回环），
**必须在构建时设置显式、可配置的 base path**（方案 B），否则子路径下绝对资源路径会白屏：

- 别名 `reverse_proxy` 会去掉 `/<alias>/` 前缀转发到 upstream，因此
  **相对路径资源**（`./assets/...`、`assets/...`）能正确解析为 `/<alias>/assets/...`；
- 但 **绝对路径资源**（`/assets/...`，即 `base: '/'`）会绕过别名直接打到入口根 →
  空 200 / 404 / 错误 MIME（如 JS 请求得到 HTML）→ 白屏。
  `lwa access review` 会对照无前缀 vs 带前缀结果并告警（`aliasResourceMismatch`）。

按框架设置（构建产物里资源引用变为相对路径或带 `/<alias>/` 前缀）：

- **Vite**：
  - `base: './'`（**双入口兼容，推荐**）：端口直达与别名入口同时可用。hash 路由通常直接可用；history 路由还需运行时 `<base href>` 或 `BASE_URL` 推导路由/API 基址，防止深链接刷新时相对路径错层。
  - `vite build --base=/<alias>/`（显式绑定别名）：仅别名入口可用，端口直达会白屏（受支持形态）。
- **CRA**：不支持相对 base，需 `PUBLIC_URL=/<alias>` 构建。
- **Next 静态导出**：`next.config.js` 设 `assetPrefix: '/<alias>/'` +
  `trailingSlash: true`。

纯静态 HTML（相对路径或无外部资源）不受影响，无需调整。
`lwa alias set` 设别名时会硬拦截绝对路径资源（IMP-023 / IMP-055）；如已用绝对 base 托管，改用 hostPort 端口直达可绕过该限制。无源码或无法重建属 C 类，建议 hostPort。
