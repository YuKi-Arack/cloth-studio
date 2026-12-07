/**
 * Host half of the cloth tuning bundle.
 *
 * The browser half cannot touch files, so every operation goes through one
 * JSON-in/JSON-out Python worker behind a same-origin route. The worker is
 * long-lived: it parses the bundle once and answers later requests from that
 * cache, which turns a five-second query into tens of milliseconds.
 *
 * 出错定位靠一条 trace：
 *   前端生成 trace → 请求体带 trace → 宿主日志记 trace → worker 日志记 trace
 *   三份日志用同一个 id 一串就串起来了。
 * 三份日志都在 `logs/` 里（host / worker / client），都是 JSONL，单文件超 4MB 轮转。
 */
import { spawn, spawnSync } from 'node:child_process'
import {
  appendFileSync, createReadStream, existsSync, mkdirSync, readFileSync, readdirSync, renameSync,
  statSync,
} from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

// 插件装在哪就用哪。以前写死作者本机路径，别人 clone 到别的盘就找不到 worker
// （面板一片空白、日志也没有），现在按本文件所在目录推，CLOTH_HOME 可覆盖。
const HERE = dirname(fileURLToPath(import.meta.url))
const HOME = process.env.CLOTH_HOME || HERE
const API = join(HOME, 'core', 'cloth_api.py')
const ROUTE = '/cloth-studio-dev'
// 插件被装成 npm 包时包目录会被升级覆盖：配置与日志放用户目录（与 core/dsh_config.py 同口径）
const PACKED = HOME.replace(/\\/g, '/').includes('node_modules')
const USER_HOME = join(process.env.LOCALAPPDATA || process.env.HOME || HOME, 'cloth-studio')
const CONFIG_FILE = PACKED ? join(USER_HOME, 'local.config.json') : join(HOME, 'local.config.json')
const DEFAULT_PYTHON = process.env.PYTHON || 'python'

/** 解释器能不能干活：lz4 是硬依赖，缺了 worker 一起来就退出（面板卡在"预热中"）。 */
function pythonWorks(bin) {
  try {
    const r = spawnSync(bin, ['-c', 'import lz4.block, lz4.frame'], { timeout: 20000 })
    return r.status === 0
  } catch {
    return false
  }
}

/**
 * DSH 自带的运行时解释器（带 lz4）。
 * 装机版不该指望用户 PATH 里的 python 恰好装了依赖——这台机器 PATH 里是 3.15，没有 lz4，
 * worker 起来就死，界面表现就是"卡预热中，然后初始化面板自己消失"。
 */
function dshRuntimes() {
  const out = []
  // DSH 的运行时默认在 %USERPROFILE%\.dsh\dsh-runtimes（有的版本在 %LOCALAPPDATA%）
  const roots = [
    process.env.DSH_RUNTIME_DIR,
    join(process.env.USERPROFILE || '', '.dsh', 'dsh-runtimes'),
    join(process.env.LOCALAPPDATA || '', '.dsh', 'dsh-runtimes'),
  ].filter(Boolean)
  for (const root of roots) {
    try {
      for (const name of readdirSync(root)) {
        out.push(join(root, name, 'dependencies', 'python', 'python.exe'))
      }
    } catch {}
  }
  return out.filter((p) => existsSync(p))
}

/**
 * python 解释器：CLOTH_PYTHON > 配置里的 python > DSH 自带运行时 > PATH 里的 python。
 * 前三个里第一个能 `import lz4` 的胜出；都不行就用第一个候选，让 worker 报原始错误。
 */
function readPython() {
  const cfg = (() => {
    try { return JSON.parse(readFileSync(CONFIG_FILE, 'utf8')) || {} } catch { return {} }
  })()
  const explicit = process.env.CLOTH_PYTHON || (cfg.python || '').trim()
  const candidates = []
  if (explicit) candidates.push(explicit)
  if (process.env.PYTHON) candidates.push(process.env.PYTHON)
  candidates.push(...dshRuntimes())
  candidates.push(DEFAULT_PYTHON)
  for (const bin of candidates) {
    if (pythonWorks(bin)) {
      if (bin !== explicit) {
        // 这时 HOST_LOG 还没初始化（常量在后面），日志失败不能把插件带崩
        try { log('python 自动选用', { python: bin, configured: explicit || null }) } catch {}
      }
      return bin
    }
  }
  try { log('error', { ev: '没有可用的 python（缺 lz4？）', tried: candidates }) } catch {}
  return candidates[0]
}
const PYTHON = readPython()
const DEFAULT_PYLIBS = ''

/** 额外 python 包目录：环境变量 > 本机配置 > 默认（项目自带的 pylibs）。 */
function readPythonPath() {
  if (process.env.CLOTH_PYTHONPATH) return process.env.CLOTH_PYTHONPATH
  try {
    const cfg = JSON.parse(readFileSync(CONFIG_FILE, 'utf8'))
    if (cfg && typeof cfg.pythonPath === 'string' && cfg.pythonPath.trim()) return cfg.pythonPath.trim()
  } catch {}
  return DEFAULT_PYLIBS
}
const PYTHON_PATH = readPythonPath()
const LOG_DIR = `${PACKED ? USER_HOME : HOME}\\logs`
const HOST_LOG = `${LOG_DIR}\\host.log`
const CLIENT_LOG = `${LOG_DIR}\\client.log`
const MAX_LOG_BYTES = 4 * 1024 * 1024
const KEEP_ROTATED = 3
const CALL_TIMEOUT_MS = 180_000

// ---------------------------------------------------------------- 日志

function ensureLogDir() {
  try {
    if (!existsSync(LOG_DIR)) mkdirSync(LOG_DIR, { recursive: true })
  } catch {}
}

/** 超过上限就改名保留一份，最多留 KEEP_ROTATED 份，避免日志把磁盘吃满。 */
function rotateIfNeeded(path) {
  try {
    if (!existsSync(path) || statSync(path).size < MAX_LOG_BYTES) return
    for (let i = KEEP_ROTATED - 1; i >= 1; i -= 1) {
      const from = `${path}.${i}`
      if (existsSync(from)) {
        try { renameSync(from, `${path}.${i + 1}`) } catch {}
      }
    }
    renameSync(path, `${path}.1`)
  } catch {}
}

function writeJsonl(path, record) {
  ensureLogDir()
  rotateIfNeeded(path)
  try {
    appendFileSync(path, `${JSON.stringify(record)}\n`, 'utf8')
  } catch {}
}

/** 人读的一行：时间 级别 事件 细节 */
function log(event, detail, level = 'info') {
  const record = { t: new Date().toISOString(), lvl: level, ev: event }
  if (detail !== undefined) record.d = detail
  writeJsonl(HOST_LOG, record)
}

function logError(event, error, extra) {
  const record = {
    t: new Date().toISOString(),
    lvl: 'error',
    ev: event,
    msg: error instanceof Error ? error.message : String(error),
    stack: error instanceof Error ? String(error.stack || '').split('\n').slice(0, 12) : undefined,
    ...(extra || {}),
  }
  writeJsonl(HOST_LOG, record)
}

function tailLines(path, count) {
  try {
    const text = readFileSync(path, 'utf8')
    const lines = text.split('\n').filter(Boolean)
    return lines.slice(-count)
  } catch (error) {
    return [`(读不到 ${path}: ${error.message})`]
  }
}

// ---------------------------------------------------------------- worker

/** 当前装着的插件版本。升级后要据此重启 worker，否则跑的还是旧代码。 */
function pkgVersion() {
  try {
    return String(JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8')).version || '')
  } catch {
    return ''
  }
}

function createWorker() {
  let child = null
  let childVersion = ''       // 这个进程是用哪个版本起的
  let buffer = ''
  let nextId = 1
  let restarts = 0
  let lastExit = null
  let lastStderr = ''            // 最近一条非噪音 stderr（worker 崩了要拿它当原因）
  const waiting = new Map()      // __id -> job

  function failAll(message) {
    for (const job of waiting.values()) job.reject(new Error(message))
    waiting.clear()
  }

  function settle(line) {
    let value
    try {
      value = JSON.parse(line)
    } catch {
      logError('worker 返回了非 JSON', new Error(line.slice(0, 200)))
      return
    }
    // 按 id 认领，晚到的旧响应直接丢掉——不然一次超时会让后面全错位
    const key = value && value.__id
    const job = key === undefined ? undefined : waiting.get(key)
    if (!job) {
      logError('收到无人认领的响应', new Error(line.slice(0, 120)), { id: key })
      return
    }
    waiting.delete(key)
    watchWorker(value)
    job.resolve(value)
  }

  function start() {
    buffer = ''
    const proc = spawn(PYTHON, [API, '--serve'], {
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe'],
      env: {
        ...process.env,
        PYTHONIOENCODING: 'utf-8',
        PYTHONUNBUFFERED: '1',
        PYTHONPATH: [PYTHON_PATH, process.env.PYTHONPATH].filter(Boolean).join(';'),
      },
    })
    log('spawn worker', { pid: proc.pid, waiting: waiting.size, restarts })
    proc.stdout.setEncoding('utf8')
    proc.stdout.on('data', (chunk) => {
      buffer += chunk
      let index
      while ((index = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, index).trim()
        buffer = buffer.slice(index + 1)
        if (line) settle(line)
      }
    })
    proc.stderr.setEncoding('utf8')
    proc.stderr.on('data', (text) => {
      const s = String(text).trim()
      // UnityPy 的版本回退警告每次都刷，不记；其它 stderr 一律留档
      if (!s || s.includes('UnityVersionFallbackWarning') || s.includes('string_version')) return
      // 探针与自我保护类的话不是错误：记成 info，免得 error 里全是 [timing]。
      const noisy = /^\[(timing|remap|profile)\]/.test(s)
        || s.startsWith('[cloth] 新扫')
        || s.includes('超过 600 MB')
      lastStderr = s.slice(0, 300)
      if (noisy) { log('worker stderr', s.slice(0, 800)); return }
      logError('worker stderr', new Error(s.slice(0, 800)))
    })
    proc.stdin.on('error', (error) => {
      logError('worker stdin 出错', error)
      if (child === proc) child = null
      failAll(`worker stdin 出错: ${error.message}`)
    })
    proc.on('error', (error) => {
      logError('worker 进程错误', error)
      if (child === proc) child = null
      failAll(`worker failed: ${error.message}`)
    })
    proc.on('exit', (code, signal) => {
      lastExit = { code, signal, at: new Date().toISOString(), waiting: waiting.size }
      log('worker exit', lastExit, code === 0 && !signal ? 'info' : 'error')
      if (child === proc) child = null
      buffer = ''
      const why = lastStderr ? `：${lastStderr}` : ''
      lastStderr = ''
      failAll(`worker 已退出（code ${code ?? 'null'}${signal ? `, ${signal}` : ''}）${why}`)
    })
    child = proc
    childVersion = pkgVersion()
    return proc
  }

  // 排队上限：面板一打开会同时发十几个只读请求（state/components/fileValues/
  // draftLoad/curves…），上限 8 时它们全被 ·后台正忙· 顶回去，配置页也会跟着
  // 显示成空白（实测 21:13 一次性刷了 4 条后台正忙，用户以为配置被清空）。
  const MAX_QUEUE = 64
  const MAX_WORKER_RSS_MB = 1200 // worker 超这个内存就重启，防止长期累积

  function watchWorker(value) {
    const rss = Number(value && value._rss_mb)
    if (!(rss > MAX_WORKER_RSS_MB) || !child) return
    log(`worker 内存 ${rss} MB 超过 ${MAX_WORKER_RSS_MB} MB，重启`, { rss }, 'warn')
    const old = child
    child = null
    restarts += 1
    failAll('worker 内存超限，已重启')
    try { old.kill() } catch {}
  }

  return {
    call(payload) {
      return new Promise((resolve, reject) => {
        if (waiting.size >= MAX_QUEUE) {
          logError('队列已满，拒绝请求', new Error('后台正忙（队列已满）'), {
            action: payload.action, queue: waiting.size,
          })
          reject(new Error('后台正忙（队列已满），请稍后再试'))
          return
        }
        // 插件升级后必须换新进程：旧 worker 里 import 的模块不会自己更新，
        // 实测升到 0.1.25 之后还原还在按 0.1.20 的老逻辑报错，查了半小时。
        if (child && childVersion && childVersion !== pkgVersion()) {
          log('插件版本变了，重启 worker', { from: childVersion, to: pkgVersion() }, 'warn')
          const old = child
          child = null
          restarts += 1
          failAll('插件已升级，worker 重启中')
          try { old.kill() } catch {}
        }
        const proc = child ?? start()
        const id = nextId++
        const trace = String(payload.trace || '?')
        const started = Date.now()
        let job
        const timer = setTimeout(() => {
          waiting.delete(id)
          logError('worker 处理超时', new Error('处理超时'), {
            action: payload.action, trace, pid: proc.pid, ms: Date.now() - started,
          })
          reject(new Error('处理超时'))
        }, CALL_TIMEOUT_MS)
        job = {
          resolve: (value) => { clearTimeout(timer); resolve(value) },
          reject: (error) => { clearTimeout(timer); reject(error) },
        }
        waiting.set(id, job)
        try {
          proc.stdin.write(`${JSON.stringify({ ...payload, __id: id })}\n`)
        } catch (error) {
          waiting.delete(id)
          logError('写入 worker 失败', error, { action: payload.action, trace })
          job.reject(new Error(`写入 worker 失败: ${error.message}`))
        }
      })
    },
    info() {
      return { pid: child ? child.pid : null, restarts, lastExit, waiting: waiting.size }
    },
    dispose() {
      if (child) {
        log('dispose worker', { pid: child.pid })
        try { child.stdin.end() } catch {}
        try { child.kill() } catch {}
        child = null
      }
      failAll('worker disposed')
    },
  }
}

// ---------------------------------------------------------------- HTTP

function sendJson(res, statusCode, value) {
  if (res.writableEnded || res.destroyed) return
  const body = Buffer.from(JSON.stringify(value), 'utf8')
  res.writeHead(statusCode, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': body.length,
    'cache-control': 'no-store',
  })
  res.end(body)
}

/** 请求体读满就返回；客户端中途断开也要返回，否则处理函数会永远挂着。 */
function readBody(req) {
  return new Promise((resolve) => {
    const chunks = []
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      resolve(value)
    }
    req.on('data', (chunk) => chunks.push(chunk))
    req.on('end', () => finish(Buffer.concat(chunks).toString('utf8')))
    req.on('close', () => finish(Buffer.concat(chunks).toString('utf8')))
    req.on('aborted', () => finish(''))
    req.on('error', () => finish(''))
    setTimeout(() => finish(''), 30_000)
  })
}

/** 请求体里的大字段（groups）只留摘要，日志不能什么都往里塞。 */
function summarise(payload) {
  const out = {}
  for (const [key, value] of Object.entries(payload)) {
    if (key === 'groups' && value && typeof value === 'object') {
      const names = Object.keys(value)
      out.groups = { count: names.length, names: names.map((n) => String(n).slice(-14)) }
    } else if (key === 'targets' && Array.isArray(value)) {
      out.targets = value.map((n) => String(n).slice(-14))
    } else if (typeof value === 'string' && value.length > 80) {
      out[key] = `${value.slice(0, 80)}…`
    } else {
      out[key] = value
    }
  }
  return out
}

export const name = 'cloth-studio'
export const inject = ['webServer']

export function apply(ctx) {
  ensureLogDir()
  const worker = createWorker()
  log('route registered', { route: ROUTE, api: API, python: PYTHON })
  // 提前把资源包解析进缓存，省得用户第一次点开还要等十几秒。
  // 但没索引的时候（新机器第一次）别预热：worker 是单线程的，state 要扫十几秒，
  // 面板的 initStatus 排在它后面，就变成"点了开始初始化半天没反应"（实测）。
  worker.call({ action: 'initStatus', trace: 'warm' })
    .then((st) => {
      log('warm status', { ready: !!st?.ready, chars: st?.artifacts?.chars ?? null })
      if (!st || !st.ready) return null
      return worker.call({ action: 'state', trace: 'warm2' })
        .then((value) => log('warm ok', { parts: value?.parts, modified: value?.modified }))
    })
    .catch((error) => logError('warm failed', error))

  // 宿主侧的兜底：插件里抛出去没人接的异常，至少留一条带栈的日志
  const onUncaught = (error) => logError('host uncaughtException', error)
  const onRejection = (reason) => logError('host unhandledRejection',
    reason instanceof Error ? reason : new Error(String(reason)))
  process.on('uncaughtException', onUncaught)
  process.on('unhandledRejection', onRejection)

  ctx.effect(
    () => ctx.webServer.register({
      kind: 'prefix',
      path: ROUTE,
      handler: async (req, res) => {
        const started = Date.now()
        let label = '?'
        let trace = '?'
        try {
          const url = new URL(req.url ?? '/', 'http://localhost')
          if (url.pathname.replace(/\/+$/, '') !== ROUTE) {
            sendJson(res, 404, { ok: false, error: 'unknown endpoint' })
            return
          }
          if (req.method !== 'POST') {
            sendJson(res, 405, { ok: false, error: 'use POST' })
            return
          }
          let payload
          try {
            const text = await readBody(req)
            payload = text ? JSON.parse(text) : {}
          } catch (error) {
            logError('请求体不是 JSON', error, { bytes: 0 })
            sendJson(res, 400, { ok: false, error: `请求不是 JSON: ${error.message}` })
            return
          }
          label = String(payload.action ?? '?')
          trace = String(payload.trace || `srv-${Date.now().toString(36)}`)
          payload.trace = trace

          // ---- 不走 worker 的三个动作：前端日志、前端错误上报、诊断包 ----
          if (label === 'clientLog') {
            for (const line of Array.isArray(payload.lines) ? payload.lines.slice(0, 200) : []) {
              writeJsonl(CLIENT_LOG, { t: new Date().toISOString(), trace, ...line })
            }
            sendJson(res, 200, { ok: true, trace })
            return
          }
          if (label === 'clientError') {
            const report = {
              t: new Date().toISOString(),
              trace,
              kind: 'clientError',
              error: payload.error || null,
              state: payload.state || null,
              breadcrumbs: Array.isArray(payload.breadcrumbs) ? payload.breadcrumbs.slice(-60) : [],
            }
            writeJsonl(CLIENT_LOG, report)
            logError('前端报错', new Error(report.error?.message || 'client error'), {
              trace, where: report.error?.where, stack: report.error?.stack,
            })
            sendJson(res, 200, { ok: true, trace })
            return
          }
          if (label === 'diag') {
            const value = {
              ok: true,
              trace,
              when: new Date().toISOString(),
              worker: worker.info(),
              files: { host: HOST_LOG, client: CLIENT_LOG, worker: `${HOME}\\logs\\worker.log` },
              host: tailLines(HOST_LOG, Number(payload.lines) || 120),
              client: tailLines(CLIENT_LOG, Number(payload.lines) || 120),
            }
            sendJson(res, 200, value)
            return
          }

          log('-> call', { trace, action: label, in: summarise(payload) })
          const value = await worker.call(payload)
          if (value && value.ok === false) {
            logError('后端返回失败', new Error(String(value.error || '未知错误')), {
              trace,
              action: label,
              ms: Date.now() - started,
              where: value.where,
              tb: value.traceback,
            })
          } else {
            log('<- ok', {
              trace,
              action: label,
              ms: Date.now() - started,
              ...(label === 'budget' ? { spare: value?.spare, blocks: (value?.blocks || []).length } : {}),
              ...(label === 'apply' || label === 'applyGrow'
                ? { grew: value?.grew, installed: !!value?.installed, md5: value?.r_md5 || value?.md5 }
                : {}),
            })
          }
          if (value && typeof value === 'object' && value.__id !== undefined) delete value.__id
          sendJson(res, 200, value)
        } catch (error) {
          logError('请求处理失败', error, {
            trace, action: label, ms: Date.now() - started,
          })
          try {
            sendJson(res, 200, {
              ok: false,
              trace,
              error: error.message,
              stack: String(error.stack || '').split('\n').slice(0, 6),
            })
          } catch {}
        }
      },
    }),
    'cloth-tune: api route',
  )

  ctx.effect(() => () => {
    process.off('uncaughtException', onUncaught)
    process.off('unhandledRejection', onRejection)
    worker.dispose()
  }, 'cloth-tune: worker')
}
