import { fileURLToPath, URL } from 'node:url'

import vue from '@vitejs/plugin-vue'
import { defineConfig, loadEnv } from 'vite'

/**
 * 管理控制台（独立前端工程）：5175。
 *
 * 代理目标**跟着网关的配置走**，不写死：
 * 从项目根目录的 `.env` 里读 `GW_ADMIN_PORT`，读不到就退回 `GW_PORT`（默认 8001）。
 *
 * 为什么要这样：管理面可以配置成独立端口（`GW_ADMIN_PORT=8101`）。
 * 如果这里写死 8001，运维在 `.env` 里把管理面挪到 8101 之后，
 * 控制台就会静默代理到一个**不提供管理面**的端口，表现为「接口全 404」——
 * 而且两边看起来都"配对了"。让它读同一份配置，就不存在两处需要同步的问题。
 *
 * `envDir` 指向上一级（项目根）是因为 `.env` 放在仓库根，不在 web/ 里。
 * 这里不担心泄漏：Vite 只把 `VITE_` 前缀的变量注入到客户端代码，
 * `GW_*` 即使被读到也不会进前端产物。
 *
 * 代理只转发 `/admin` 与 `/health`：控制台永远不碰业务面 `/v1/*` ——
 * 那是给业务系统用 API Key 调的，管理界面拿着管理员 token 去调它既没意义，
 * 也会把两类凭据混在一起。
 *
 * 之所以是独立工程而不是网关内嵌页面：网关要保证 SSE 长连接的稳定性，
 * 静态资源与前端构建产物不该进入同一个发布单元（`网关不内嵌前端页面`）。
 *
 * 监听 127.0.0.1：本机开发用。生产由 Nginx 承接同样的转发并加 TLS。
 */
export default defineConfig(({ mode }) => {
  const projectRoot = fileURLToPath(new URL('..', import.meta.url))
  const rootEnv = loadEnv(mode, projectRoot, 'GW_')

  const adminPort = rootEnv.GW_ADMIN_PORT && rootEnv.GW_ADMIN_PORT !== '0'
    ? rootEnv.GW_ADMIN_PORT
    : rootEnv.GW_PORT || '8001'
  const target = `http://127.0.0.1:${adminPort}`

  // 让「代理到哪儿」在启动时就能看见 —— 排查 404 时第一个要确认的就是它
  console.log(`[管理控制台] 代理 /admin、/health → ${target}` +
    (rootEnv.GW_ADMIN_PORT && rootEnv.GW_ADMIN_PORT !== '0'
      ? `（读自 .env 的 GW_ADMIN_PORT=${rootEnv.GW_ADMIN_PORT}）`
      : '（.env 未设 GW_ADMIN_PORT，管理面与业务同端口）'))

  return {
    plugins: [vue()],
    envDir: projectRoot,
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
      },
    },
    server: {
      host: '127.0.0.1',
      port: 5175,
      // watch 忽略临时文件：原子写在 Windows 上会触发 EBUSY，把 dev server 打死
      watch: {
        ignored: ['**/.*.tmpdir/**', '**/*.tmp', '**/dist/**', '**/node_modules*/**'],
      },
      proxy: {
        '/admin': { target, changeOrigin: true },
        '/health': { target, changeOrigin: true },
      },
    },
  }
})
