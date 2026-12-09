window.__ModuleLoader__.load({
  id: '@local/cloth-studio-dev',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useState, useEffect, useCallback, useRef } = React

    // ---------------------------------------------------------------- 诊断日志
    // 一条 trace 串起三层：浏览器这条 → 宿主 logs/host.log → 后端 logs/worker.log。
    // 出问题时把 trace 一搜，就知道是谁发的、后端算到哪一步、当时界面什么状态。
    const makeTrace = () => `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`
    let currentTrace = makeTrace()
    const logBuf = []        // 待上报的行
    const crumbs = []        // 最近的操作轨迹，报错时一起带上去
    let flushTimer = null

    const nowIso = () => new Date().toISOString()
    const briefOf = (v) => {
      try {
        const s = JSON.stringify(v)
        return s && s.length > 260 ? `${s.slice(0, 260)}…` : s
      } catch { return String(v) }
    }

    function crumb(ev, data) {
      crumbs.push({ t: nowIso(), ev, d: data === undefined ? undefined : briefOf(data) })
      if (crumbs.length > 60) crumbs.shift()
    }

    function pushLog(level, ev, data) {
      logBuf.push({ lvl: level, ev, d: data === undefined ? undefined : briefOf(data) })
      if (logBuf.length > 200) logBuf.shift()
      scheduleFlush()
    }

    function scheduleFlush() {
      if (flushTimer) return
      flushTimer = setTimeout(() => { flushTimer = null; flushLogs() }, 1200)
    }

    async function flushLogs() {
      if (!logBuf.length) return
      const lines = logBuf.splice(0, logBuf.length)
      try {
        await fetch(ROUTE, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ action: 'clientLog', trace: currentTrace, lines }),
        })
      } catch {
        if (logBuf.length < 120) logBuf.unshift(...lines.slice(-80))
      }
    }

    async function reportError(where, error, extra) {
      const trace = currentTrace
      const rec = {
        action: 'clientError',
        trace,
        error: {
          where,
          message: String((error && error.message) || error),
          stack: String((error && error.stack) || '').split('\n').slice(0, 14),
        },
        state: extra || null,
        breadcrumbs: crumbs.slice(-40),
      }
      pushLog('error', `报错 @ ${where}`, rec.error.message)
      try {
        await fetch(ROUTE, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify(rec),
        })
      } catch {}
      return trace
    }

    async function copyText(text) {
      try {
        await navigator.clipboard.writeText(text)
        return true
      } catch {
        try {
          const ta = document.createElement('textarea')
          ta.value = text
          ta.style.position = 'fixed'
          ta.style.opacity = '0'
          document.body.append(ta)
          ta.select()
          document.execCommand('copy')
          ta.remove()
          return true
        } catch { return false }
      }
    }

    // 渲染期抛错会整块白屏，这里兜住并留一条带 trace 的记录
    class ErrorBoundary extends React.Component {
      constructor(props) {
        super(props)
        this.state = { error: null, trace: currentTrace }
      }

      static getDerivedStateFromError(error) {
        return { error }
      }

      componentDidCatch(error, info) {
        reportError(this.props.where || 'render', error, {
          componentStack: String((info && info.componentStack) || '').slice(0, 1500),
        })
      }

      render() {
        if (!this.state.error) return this.props.children
        return h('div', { className: 'ct-card ct-crash' },
          h('div', { className: 'ct-h1' }, '面板出错了（游戏文件没被动过）'),
          h('div', { className: 'ct-status' }, String((this.state.error && this.state.error.message) || this.state.error)),
          h('div', { className: 'ct-hint' }, `trace ${this.state.trace} · 已经写进 logs/client.log`),
          h('div', { className: 'ct-fields', style: { marginTop: 8 } },
            h('button', {
              className: 'ct-btn',
              onClick: () => {
                currentTrace = makeTrace()
                this.setState({ error: null, trace: currentTrace })
              },
            }, '重试'),
            h('button', {
              className: 'ct-btn',
              onClick: () => copyText(JSON.stringify({
                trace: this.state.trace,
                message: String((this.state.error && this.state.error.message) || ''),
                stack: String((this.state.error && this.state.error.stack) || ''),
              }, null, 2)),
            }, '复制错误')))
      }
    }

    function Panel() {
      return h(ErrorBoundary, { where: 'settings.section' }, h(Section))
    }

    // ---- 参数动力学推导：只用于画曲线，绝不参与写包 ----
    // 目的：把"这组参数大概什么手感"提前看出来，省得进游戏试。
    // 模型是二阶阻尼振荡 + 一阶平滑滞后，参数按实测语义映射。
    const deriveDynamics = (p) => {
      const pick = (k, d) => (p && typeof p[k] === 'number' ? p[k] : d)
      const distance = pick('distance', 0.30)
      const angleRestore = pick('angleRestore', 0.30)
      const tether = pick('tether', 0.30)
      const damping = pick('damping', 0.10)
      const attenuation = pick('attenuation', 0.40)
      const smoothing = pick('smoothing', 0.40)
      const gravity = pick('gravity', 1.5)
      const blend = pick('blendWeight', 0.5)
      const springLimit = pick('springLimit', 0.2)

      const k = 0.45 * distance + 0.35 * angleRestore + 0.20 * tether
      const omega = 2 * Math.PI * (1.20 + 9 * Math.min(1, Math.max(0, k)))   // 固有角频率
      let zeta = 0.90 * damping + 0.30 * attenuation + 0.08 * (1 - smoothing)
      zeta = Math.min(3, Math.max(0.02, zeta))                                // 阻尼比
      const tau = 0.02 + Math.max(0, Math.min(1, smoothing)) * 0.20          // 平滑滞后
      const sag = gravity > 0
        ? gravity / (0.6 + 3 * distance + 2 * tether + angleRestore)          // 静态下垂
        : 0
      const omegaD = zeta < 1 ? omega * Math.sqrt(1 - zeta * zeta) : 0
      const settle = zeta >= 1 ? 0.05 : Math.log(20) / (zeta * omega)         // 稳定到 5%
      const cycles = zeta < 1 ? Math.max(0, omegaD * settle / (2 * Math.PI)) : 0
      const wobble = Math.min(1, blend) * Math.min(1, springLimit * 3)
      return { k, omega, zeta, tau, sag, settle, cycles, wobble, gravity, blend }
    }

    const verdictOf = (d) => {
      if (d.zeta < 0.05) return { tone: 'bad', text: '几乎不衰减：会一直抖，进游戏基本是死亡螺旋' }
      if (d.zeta < 0.15) return { tone: 'warn', text: '晃很多下才停：弹，但容易显得飘' }
      if (d.zeta < 0.60) return { tone: 'good', text: '有弹性、能收住：常见的安全区' }
      if (d.zeta < 1.2) return { tone: 'good', text: '偏闷：回弹快，手感"重"' }
      return { tone: 'warn', text: '过阻尼：几乎不回弹，像块板子' }
    }

    // ---- 绘制：把位移响应画到任意高度（主曲线和档位小图共用）----
    const paintCurve = (cv, params, H, dyn) => {
      if (!cv || typeof cv.getContext !== 'function') return
      // 优先用后端 tier_model 算出来的手感（唯一来源）；还没回来时才退回本地近似
      const d = dyn || deriveDynamics(params || {})
      let W = 600
      try { W = Math.max(200, Math.round(cv.getBoundingClientRect().width) || 600) } catch {}
      const dpr = window.devicePixelRatio || 1
      cv.width = Math.round(W * dpr)
      cv.height = Math.round(H * dpr)
      if (cv.style) { cv.style.width = '100%'; cv.style.height = H + 'px' }
      const g = cv.getContext('2d')
      if (!g) return
      try {
        g.setTransform(dpr, 0, 0, dpr, 0, 0)
        g.clearRect(0, 0, W, H)
        const left = H > 100 ? 34 : 10
        const x0 = left, x1 = W - 8
        const yMid = H / 2
        const amp = Math.max(10, H / 2 - 12)
        const T = 1.3
        const xAt = (t) => x0 + (x1 - x0) * (t / T)
        g.strokeStyle = 'rgba(120,120,140,0.35)'
        g.setLineDash([4, 4]); g.lineWidth = 1
        g.beginPath(); g.moveTo(x0, yMid); g.lineTo(x1, yMid); g.stroke()
        g.setLineDash([])
        g.strokeStyle = 'rgba(120,120,140,0.16)'
        for (let t = 0; t <= T + 0.001; t += 0.2) {
          g.beginPath(); g.moveTo(xAt(t), 6); g.lineTo(xAt(t), H - 6); g.stroke()
        }
        const shape = (t) => {
          const env = Math.exp(-d.zeta * d.omega * t)
          const osc = d.zeta < 1 ? Math.cos(d.omega * Math.sqrt(1 - d.zeta * d.zeta) * t)
            : Math.exp(-d.omega * t * 0.2)
          return env * osc * (1 - Math.exp(-t / Math.max(0.01, d.tau)))
        }
        let peak = 0
        for (let i = 0; i <= 400; i++) peak = Math.max(peak, Math.abs(shape(T * i / 400)))
        const scale = amp / (peak || 1)
        g.strokeStyle = '#6b7cff'; g.lineWidth = H > 100 ? 2 : 1.5
        g.beginPath()
        for (let i = 0; i <= 400; i++) {
          const t = T * i / 400
          const x = xAt(t), y = yMid - scale * shape(t)
          if (i === 0) g.moveTo(x, y); else g.lineTo(x, y)
        }
        g.stroke()
        if (H > 100) {
          g.fillStyle = 'rgba(120,120,140,0.85)'
          g.font = '11px system-ui, sans-serif'
          g.fillText('0', x0 - 6, H - 4)
          g.fillText('0.65s', xAt(0.65) - 12, H - 4)
          g.fillText('1.3s', x1 - 18, H - 4)
          g.fillText('位移', 2, 18)
        }
      } catch { /* 画布不可用时静默 */ }
    }

    const CurveCanvas = ({ params, height, dyn }) => {
      const ref = useRef(null)
      const d = dyn || deriveDynamics(params || {})
      const H = height || 148
      const key = [H, d.omega, d.zeta, d.tau].join('|')
      useEffect(() => { paintCurve(ref.current, params || {}, H, dyn) }, [key])
      return h('canvas', { ref, className: 'ct-curve', style: { height: H + 'px' } })
    }

    // 资源里真实的 AnimationCurve（关键帧）画布
    const KeyframePainter = ({ keys, height }) => {
      const ref = useRef(null)
      const H = height || 62
      const sig = JSON.stringify(keys || [])
      useEffect(() => {
        const cv = ref.current
        if (!cv) return
        try {
          const dpr = window.devicePixelRatio || 1
          const W = cv.clientWidth || 240
          cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr)
          const g = cv.getContext('2d')
          if (!g) return
          g.setTransform(dpr, 0, 0, dpr, 0, 0)
          g.clearRect(0, 0, W, H)
          const padB = 8, padT = 6
          const x = (t) => t * (W - 2) + 1
          const y = (v) => H - padB - v * (H - padB - padT)
          g.strokeStyle = 'rgba(120,120,140,0.2)'; g.lineWidth = 1
          g.beginPath(); g.moveTo(0, y(0)); g.lineTo(W, y(0)); g.stroke()
          g.strokeStyle = 'rgba(120,120,140,0.12)'
          g.beginPath(); g.moveTo(0, y(1)); g.lineTo(W, y(1)); g.stroke()
          const pts = (keys || []).slice().sort((a, b) => a.t - b.t)
          if (!pts.length) return
          g.strokeStyle = '#6b7cff'; g.lineWidth = 2
          g.beginPath()
          pts.forEach((k, i) => { const px = x(k.t), py = y(k.v); if (i === 0) g.moveTo(px, py); else g.lineTo(px, py) })
          g.stroke()
          pts.forEach((k) => {
            g.fillStyle = '#6b7cff'
            g.beginPath(); g.arc(x(k.t), y(k.v), 3, 0, Math.PI * 2); g.fill()
          })
        } catch { /* 画布不可用时静默 */ }
      }, [sig, H])
      return h('canvas', { ref, style: { width: '100%', height: H + 'px', display: 'block' } })
    }

    // 主曲线卡：一张大图 + 一堆数值 + 判定
    const CurveCard = ({ params, dyn }) => {
      // dyn 来自后端 predict（含这块的几何），没拿到才退回本地近似
      const d = dyn || deriveDynamics(params || {})
      const v = verdictOf(d)
      const chip = (text) => h('span', { className: 'ct-metric' }, text)
      return h('div', null,
        h(CurveCanvas, { params, height: 148, dyn }),
        h('div', { className: 'ct-metrics' },
          chip(`频率 ${(d.omega / (2 * Math.PI)).toFixed(2)} Hz`),
          chip(`阻尼比 ζ ${d.zeta.toFixed(2)}`),
          chip(`振荡 ${d.cycles.toFixed(1)} 次`),
          chip(`稳定 ${d.zeta >= 1 ? '<0.1' : d.settle.toFixed(2)} s`),
          chip(`滞后 ${d.tau.toFixed(2)} s`),
          chip(`幅度 ${Math.round((d.blend || 0.5) * 100)}%`),
          d.sag > 0 ? chip(`静态下垂 ${d.sag.toFixed(2)}`) : null),
        h('div', { className: `ct-verdict ct-verdict-${v.tone}` }, v.text),
      )
    }

    // ---- 胸部基础对照：小 / 中 / 大 三档基准 ----
    // 尺寸越大越需要支撑：springPower 更低（晃幅小）、springLimit 更高、
    // distance/angleRestore 更高（不易塌）、gravity 略高（有重量感）。
    const readFlag = (key, dflt) => {
      try {
        const raw = window.localStorage.getItem('cloth-flag-' + key)
        return raw === null ? dflt : raw === '1'
      } catch { return dflt }
    }
    const writeFlag = (key, on) => {
      try { window.localStorage.setItem('cloth-flag-' + key, on ? '1' : '0') } catch {}
    }
    // 分组的折叠状态按标题记，跨会话保留：调惯了的组折起来，视线不被占
    const FOLD_STORE = 'cloth-studio.fold'
    const readFold = () => {
      try {
        const raw = window.localStorage.getItem(FOLD_STORE)
        const v = raw ? JSON.parse(raw) : null
        return v && typeof v === 'object' ? v : {}
      } catch { return {} }
    }
    const writeFold = (value) => {
      try { window.localStorage.setItem(FOLD_STORE, JSON.stringify(value)) } catch {}
    }
    // 按块算的档位（v2）：几何来自资源，三档目标由后端 tier_model 现算。
    // 套用只改"当前这一块"，不再一次改一堆勾选的组件。
    // 「自动」只是按资源里那几颗粒子粗算（同一套胸部模板的角色量出来一样大），
    // 真要按大小调手感得手动选 —— 这是用户 2026-12-04 定下的分工。
    const TIER_SIZE_NAMES = ['自动（粗算）', '小', '中', '大']
    const readTierSize = (char, block) => {
      try {
        const raw = window.localStorage.getItem(`cloth-studio.tier-size.${char}.${block}`)
        const n = Number(raw)
        return Number.isFinite(n) && n >= 0 && n <= 3 ? n : 0
      } catch { return 0 }
    }
    const writeTierSize = (char, block, n) => {
      try { window.localStorage.setItem(`cloth-studio.tier-size.${char}.${block}`, String(n)) } catch {}
    }

    // ---- 基准值：自动分档的锚。默认 = 1_07_101010 那组（用户定稿的那版）。
    // 改成"可调"的理由：这套基准只在一两个块上验证过，换块/换体型就该能挪，
    // 而不是每次去改代码。存盘在 physics/base.json，三档永远 = 基准 × 档位倍数。
    // 可折叠的卡片：第一个子元素当"表头"（原样保留），其余当"内容"。
    // 折叠状态存 localStorage，重开面板还记得。
    // 组件清单和底部安装条故意不用它 —— 那两个永远要看得见。
    const FoldCard = ({ id, children, defaultOpen = true }) => {
      const key = `cloth-studio.fold.${id}`
      const [open, setOpen] = useState(() => {
        try {
          const v = window.localStorage.getItem(key)
          // 没存过就是"展开"（QA 的 localStorage 桩返回 undefined，不是 null）
          return (v === null || v === undefined || v === '') ? !!defaultOpen : v === '1'
        } catch { return !!defaultOpen }
      })
      useEffect(() => {
        try { window.localStorage.setItem(key, open ? '1' : '0') } catch { /* 存不下就算了 */ }
      }, [key, open])
      // 不用 React.Children（QA 的 React 桩里头没有）：多子元素一律是数组
      const arr = Array.isArray(children) ? children : (children === undefined || children === null ? [] : [children])
      const head = arr.length ? arr[0] : null
      const body = arr.slice(1)
      return h('div', { className: 'ct-card' + (open ? '' : ' ct-card-folded'), 'data-fold': id },
        h('div', { className: 'ct-fold-head' },
          h('div', { className: 'ct-fold-main' }, head),
          h('button', {
            className: 'ct-fold',
            type: 'button',
            title: open ? '折叠这一块' : '展开这一块',
            'aria-expanded': open ? 'true' : 'false',
            onClick: () => setOpen((v) => !v),
          }, open ? '▾' : '▸')),
        open ? body : null)
    }

    const BASE_LABELS = {
      spring: ['弹簧强度 springPower', 0.001, 0.20, 0.001],
      springLimit: ['弹簧范围 springLimit', 0.06, 0.45, 0.01],
      maxDistance: ['最大位移 maxDistance', 0.06, 0.45, 0.01],
      damping: ['阻尼 damping', 0, 0.50, 0.005],
      blend: ['强度 blendWeight', 0.05, 0.48, 0.01],
      gravity: ['重力 gravity', 0, 2, 0.01],
      atten: ['减速 attenuation', 0, 1, 0.01],
      distance: ['结构刚度 distance', 0, 1, 0.01],
      angleRestore: ['角度回正 angleRestore', 0, 1, 0.01],
      tether: ['拉扯 tether', 0, 1, 0.01],
    }

    const BaseCard = ({ onSaved }) => {
      const [info, setInfo] = useState(null)
      const [draft, setDraft] = useState({})
      const [busy, setBusy] = useState(false)
      const [err, setErr] = useState('')
      const load = useCallback(async () => {
        const r = await call({ action: 'baseGet' })
        // 老宿主/别的动作桩可能回 ok 但不带 base —— 没 base 就当读不到，别让整块面板崩掉
        if (r && r.ok && r.base) { setInfo(r); setDraft(r.base); setErr('') }
        else setErr((r && (r.error || '宿主没返回基准值')) || '读不到基准值')
      }, [])
      useEffect(() => { load() }, [load])
      const save = async () => {
        setBusy(true)
        try {
          const r = await call({ action: 'baseSet', base: draft })
          if (!r.ok || !r.base) { setErr((r && r.error) || '保存失败'); return }
          setInfo(r); setDraft(r.base || {}); setErr('')
          if (onSaved) onSaved()
        } catch (e) { setErr(String(e.message || e)) } finally { setBusy(false) }
      }
      const reset = async () => {
        setBusy(true)
        try {
          const r = await call({ action: 'baseReset' })
          if (!r.ok || !r.base) { setErr((r && r.error) || '恢复失败'); return }
          setInfo(r); setDraft(r.base || {}); setErr('')
          if (onSaved) onSaved()
        } catch (e) { setErr(String(e.message || e)) } finally { setBusy(false) }
      }
      const changed = Object.keys(draft).some((k) => info && !numEq(draft[k], info.base[k]))
      const keys = (info && info.keys) || Object.keys(BASE_LABELS)
      return h(FoldCard, { id: 'base' },
        h('div', { className: 'ct-budget-top' },
          h('div', { className: 'ct-h2' }, '基准值（自动分档的锚）'),
          h('span', { className: 'ct-hint' },
            '三档 = 基准 × 倍数（柔和 弹簧×2.2 / 弹 弹簧×0.85），标准档就是这里的值本身'),
          changed
            ? h('em', { className: 'ct-unsaved', title: '改了还没保存' }, '未保存')
            : null,
        ),
        err ? h('div', { className: 'ct-preview-warn' }, err) : null,
        (info && info.base)
          ? h('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fill,minmax(250px,1fr))', gap: '6px 14px', marginTop: 8 } },
            keys.filter((k) => BASE_LABELS[k]).map((k) => {
              const [label, lo, hi, step] = BASE_LABELS[k]
              const cur = info.base[k]
              const isDef = numEq(cur, info.default[k])
              return h('div', { key: k, style: { display: 'flex', alignItems: 'center', gap: 6 } },
                h('label', { style: { flex: '1 1 auto', minWidth: 0 }, title: `${label}\n默认 ${info.default[k]}${isDef ? '（当前=默认）' : ''}` },
                  h('span', { className: 'ct-pname' }, label)),
                h('input', {
                  className: 'ct-num',
                  type: 'number',
                  step, min: lo, max: hi,
                  value: draft[k] === undefined ? cur : draft[k],
                  onChange: (e) => {
                    const v = Number(e.target.value)
                    if (!Number.isFinite(v)) return
                    setDraft((d) => ({ ...d, [k]: v }))
                  },
                }))
            }))
          : h('div', { className: 'ct-hint' }, '载入中…'),
        h('div', { className: 'ct-bar', style: { marginTop: 8 } },
          h('button', { className: 'ct-btn ct-btn-mini', disabled: busy || !info, onClick: save }, '保存基准'),
          h('button', { className: 'ct-btn ct-btn-mini', disabled: busy || !info, onClick: reset }, '恢复默认（101010 那组）'),
          h('span', { className: 'ct-hint' }, info && info.default ? `默认：spring ${info.default.spring} · limit ${info.default.springLimit} · maxD ${info.default.maxDistance} · damping ${info.default.damping} · blend ${info.default.blend}` : ''),
        ),
      )
    }

    const BlockTiers = ({ char, block, onApply, ver }) => {
      const [data, setData] = useState(null)
      const [size, setSize] = useState(() => readTierSize(char, block))
      const [busy, setBusy] = useState(false)
      const [err, setErr] = useState('')
      useEffect(() => {
        if (!char || !block) { setData(null); return }
        let alive = true
        setBusy(true)
        setErr('')
        call({ action: 'tiers', char, block, size }).then((r) => {
          if (!alive) return
          setBusy(false)
          if (r && r.ok) { setData(r); setErr('') } else { setData(null); setErr((r && r.error) || '算不出来') }
        }).catch((e) => { if (alive) { setBusy(false); setErr(String(e.message || e)) } })
        return () => { alive = false }
      }, [char, block, size, ver])
      const geo = data && data.geo
      const pick = (n) => {
        setSize(n)
        writeTierSize(char, block, n)
      }
      return h('div', null,
        h('div', { className: 'ct-bar', style: { marginBottom: 8 } },
          h('span', { className: 'ct-hint' }, '胸部大小'),
          TIER_SIZE_NAMES.map((nm, i) => h('button', {
            key: nm,
            className: `ct-part${size === i ? ' ct-part-on' : ''}`,
            onClick: () => pick(i),
            title: i === 0
              ? '按资源里量出来的粒子尺寸粗算（同一套胸部模板的角色会算出一样大，精确的用手动）'
              : `按「${nm}」算：小 = 更硬更快、大 = 更软更久（刚度/阻尼/范围一起缩放）`,
          }, nm))),
        !block ? h('div', { className: 'ct-sub' }, '先选一个组件')
          : busy && !data ? h('div', { className: 'ct-sub' }, '算档位…')
            : err ? h('div', { className: 'ct-sub' }, `算不出来：${err}`)
              : !data ? null : h('div', null,
                h('div', { className: 'ct-hint', style: { marginBottom: 6 } },
                  `${data.block} · ${data.kind} · ${geo.n} 点（自由 ${geo.n_free}）`
                  + ` · 杠杆 ${(geo.L * 100).toFixed(1)}cm · 间距 ${(geo.d * 100).toFixed(1)}cm`
                  + (size === 0 ? ' · 尺寸自动（粗算，精确请手动选）'
                    : ` · 尺寸按「${TIER_SIZE_NAMES[size]}」`)),
                data.warning
                  ? h('div', { className: 'ct-warn' }, `⚠ ${data.warning}`)
                  : null,
                h('div', { className: 'ct-tiers' }, (data.plans || []).map((plan) => {
                  const q = plan.predict || {}
                  const pa = plan.params || {}
                  return h('div', { key: plan.level, className: 'ct-tier' },
                    h('div', { className: 'ct-tier-head' }, h('b', null, plan.label),
                      h('span', { className: 'ct-hint' }, `范围 ${Number(q.amp).toFixed(2)}`)),
                    h('div', { className: 'ct-tier-nums' },
                      h('span', { className: 'ct-metric' }, `f ${q.freq} Hz`),
                      h('span', { className: 'ct-metric' }, `ζ ${q.zeta}`),
                      h('span', { className: 'ct-metric' }, `稳定 ${q.settle}s`),
                      h('span', { className: 'ct-metric' }, `弹簧 ${Number(pa.springPower).toFixed(4)}`),
                      h('span', { className: 'ct-metric' }, `阻尼 ${Number(pa.damping).toFixed(3)}`),
                      h('span', { className: 'ct-metric' }, `结构 ${Number(pa.distance).toFixed(3)}`)),
                    h('div', { className: 'ct-bar', style: { marginTop: 8 } },
                      h('button', {
                        className: 'ct-btn',
                        onClick: () => onApply(pa),
                      }, '套用这档')))
                })),
              ),
        h('div', { className: 'ct-sub', style: { marginTop: 8 } },
          '三档不再是固定数字表：后端按这块布的「点数 + 杠杆长度 + 布型」现算目标'
          + '（末端幅度占比 / 阻尼比 / 稳定时间），再反解参数。套用只改当前这一块。'),
      )
    }

    // 失焦才提交，否则输入 "0.5" 时打完 "0." 就被夹回 0 了
    const NumField = ({ value, min, max, step, onCommit, style, disabled }) => {
      const [draft, setDraft] = useState(() => Number(value).toFixed(3))
      useEffect(() => { setDraft(Number(value).toFixed(3)) }, [value])
      const commit = () => {
        const v = Number(draft)
        if (Number.isNaN(v)) { setDraft(Number(value).toFixed(3)); return }
        const c = Math.min(max, Math.max(min, v))
        setDraft(c.toFixed(3))
        onCommit(c)
      }
      return h('input', {
        className: 'ct-num', style, type: 'number', min, max, step,
        disabled: !!disabled,
        value: draft,
        onChange: (e) => setDraft(e.target.value),
        onBlur: commit,
        onKeyDown: (e) => { if (e.key === 'Enter') e.currentTarget.blur() },
      })
    }

    const TIPS = {
      blendWeight: '官方 Blend Weight：原始姿势与模拟结果的混合比例（0~1）。\n调高：更偏物理模拟，布料更自由、动作幅度更大；\n调低：更偏动画原姿势，更硬、更贴原形。',
      damping: '官方 damping：空气阻力。\n调高：阻力大，摆动很快衰减、停下来；\n调低：阻力小，摆动持续更久。',
      gravity: '官方 Gravity（0~10，默认 5）：重力大小，方向由 gravityDirection 决定。\n调高：下坠感强、布料更垂；\n调低：更轻飘，0 就是不受重力。',
      distance: '官方 distanceConstraint.stiffness：整体连接的刚度。\n调高：连接更硬，不容易被拉长；\n调低：顶点之间能被拉开、变形。',
      tether: '官方 tetherConstraint.distanceCompression：顶点能靠近起点的最大缩小限界（0 = 不缩小）。\n调高：允许缩得更贴向起点；\n调低：几乎不能收缩，形状更容易撑开。',
      friction: '官方 colliderCollisionConstraint.friction：动摩擦/静摩擦合用（Unity 检视面板限制 0~0.5）。\n调高：碰到碰撞体更不滑；\n调低：容易滑走。',
      attenuation: '官方 velocityAttenuation：回正过程中的速度衰减。\n调高：回正时速度被吃掉，慢慢归位、不回弹；\n调低：回正会冲过头再弹回来。',
      smoothing: '官方 movementInertiaSmoothing：世界移动影响的平滑。\n调高：世界移动对布料的影响变化更缓（急停/转向时更拖）；\n调低：立即跟随，反应更直接。',
      angleRestore: '官方 angleRestorationConstraint.stiffness：角度回正的恢复力。\n调高：回正更强、更快回到原角度；\n调低：回正力弱，容易塌下来。',
      pose: '官方 animationPoseRatio：初始姿势与动画姿势的混合比例。\n调高：更多反映动画姿势；\n调低：更贴近初始姿势（像静止垂着）。',
      springPower: '官方 springPower（0.001~0.2）：弹簧强度。\n调高：弹簧更硬，回位更快、位移幅度更大；\n调低：更软，弹得慢、更晃。',
      springLimit: '官方 limitDistance：顶点离开原点的最大距离。\n调高：弹簧能走得更远（幅度大，容易穿）；\n调低：被限制在原点附近，幅度小。',
      bend: '官方 triangleBendingConstraint.stiffness：三角弯曲/体积的恢复力。\n调高：弯折后更硬、形状更保；\n调低：容易弯折、塌陷。',
      wind: '官方 wind.influence（0~2，1=100%）：风的整体影响率。\n调高：风的影响更大；\n调低：更小，0 就是不受风。',
      moveLimit: '官方 movementSpeedLimit（m/s）：世界移动速度上限。\n调高：允许更大的世界速度传导给布料（急停甩得远）；\n调低：超过上限就被截断。',
      particleLimit: '官方 particleSpeedLimit（m/s）：粒子速度上限。\n调高：粒子能跑得更快、幅度更大；\n调低：速度被夹住，更稳。',
      radius: '官方 radius：粒子半径。\n调高：粒子更粗，碰撞判定更早、更厚；\n调低：更细，更容易钻进缝里。',
      inertiaWorld: '官方 worldInertia（World Influence）：世界移动/旋转的影响。\n调高：角色移动旋转更明显地传导给布料；\n调低：布料不太受世界移动影响。',
      inertiaLocal: '官方 localInertia（Local Influence）：角色自身动作的影响。\n调高：动画带动的惯性更大；\n调低：更小。',
      springUse: '官方 useSpring：是否启用弹簧。\n=1：启用（骨弹簧的弹跳全靠这个）；\n=0：关闭，弹簧位移消失。',
      useAngleRestore: '官方 useAngleRestoration：是否启用角度回正。\n=1：启用；\n=0：关闭，布料不会自己回正。',
      gravityDirX: '官方 gravityDirection.x：重力世界方向的 X 分量（默认 (0,-1,0)）。\n只改方向，不改大小。',
      gravityDirY: '官方 gravityDirection.y：重力世界方向的 Y 分量（默认 -1，即朝下）。\n只改方向，不改大小。',
      gravityDirZ: '官方 gravityDirection.z：重力世界方向的 Z 分量（默认 0）。\n只改方向，不改大小。',
      gravityFalloff: '官方 gravityFalloff（0~1）：初始姿势的重力衰减率。\n调高：初始姿势下重力越弱，越接近 1 越不下垂；\n调低：任何姿势都是 100% 重力。',
      angleGravityFalloff: '官方 angleRestorationConstraint.gravityFalloff：回正力的重力方向衰减。\n调高：沿重力方向的回正更弱；\n调低：回正力不随方向衰减。\n官方备注：即使重力为 0，这个衰减也会生效。',
      stabilizeTime: '官方 stablizationTimeAfterReset（秒）：重置后的速度稳定时间。\n调高：重置后速度过渡更缓、更稳；\n调低：立即响应，容易出现速度突变。',
      angleLimitUse: '官方 useAngleLimit：是否启用角度限制。\n=1：启用；\n=0：关闭。',
      angleLimitAngle: '官方 limitAngle（度）：限制角度。\n调高：允许张开得更大；\n调低：限制更紧。',
      angleLimitStiff: '官方 stiffness：角度限制的基准刚度。\n调高：越界回弹更硬；\n调低：软限制，能被压过去。',
      selfMode: '官方 selfMode：0=None 关闭，2=FullMesh（点-三角 + 边-边 + 相交）。\nPoint(1) 已废弃。\n官方限制：需要网格连接（MeshCloth / BoneCloth 的网格连接）才有面可判。',
      selfThickness: '官方 surfaceThickness（曲线，默认 0.005）：自碰撞图元的厚度。\n调高：布料与自身保持更厚的距离，更不容易互穿（过大会膨胀）；\n调低：更薄，容易互穿。\n官方：厚度是双方相加。',
      clothMass: '官方 clothMass（0~1）：布料重量，只在相互碰撞里用。\n调高：在相互碰撞中更重，被对方推得少；\n调低：更容易被推。',
      colliderMode: '官方 colliderCollisionConstraint.mode：0=None 关闭，1=Point 点判定，2=Edge 边判定（更准、更贵）。\n官方限制：骨弹簧固定为 Point。',
      colliderLimitDist: '官方 limitDistance（默认 0.05）：顶点被碰撞体推开时离开原点的最大距离。\n调高：能被推得更远；\n调低：被按在原点附近。\n官方注明：目前只有 BoneSpring 使用这个字段。',
      maxDistance: '官方 maxDistance：最大移动范围（离开原点的最大距离）。\n调高：允许走得更远；\n调低：被限制在原点附近。',
      maxDistUse: '官方 useMaxDistance：是否启用最大移动范围。\n=1：启用；\n=0：关闭。',
      backstop: '官方 useBackstop：是否启用背挡（把顶点保持在背挡球外）。\n=1：启用；\n=0：关闭。\n官方限制：骨弹簧不支持背挡。',
      backstopRadius: '官方 backstopRadius（0.1~10）：背挡球半径。\n调高：背挡球更大，布料被撑得更开；\n调低：更小、更贴。',
      backstopDist: '官方 backstopDistance：顶点到背挡球的距离。\n调高：布料离球更远（更鼓、更防穿）；\n调低：更贴球。',
      motionStiff: '官方 motionConstraint.stiffness：背挡的斥力（repulsive force）。\n调高：被推开得更硬、回弹快；\n调低：软，可能被压穿。',
      windFrequency: '官方 wind.frequency：摇晃周期，值越大周期越快。\n调高：摆动更快；\n调低：更慢。',
      windTurbulence: '官方 wind.turbulence：乱流率。\n调高：更紊乱；\n调低：更规整。',
      windBlend: '官方 wind.blend：正弦波与噪声波的混合率（0=正弦，1=噪声）。\n调高：更随机；\n调低：更规则。',
      windSync: '官方 wind.synchronization：基线同步率。\n调高：各顶点一起动（整体摆）；\n调低：各点错开。',
      windDepth: '官方 wind.depthWeight：深度影响率。\n调高：按顶点深度给风加权（深浅影响不同）；\n调低：所有顶点受风一致。',
      windMoving: '官方 wind.movingWind（m/s）：移动时的风速。\n调高：走动/跑动时布料被吹得更明显；\n调低：更小，0 就是没有。',
      springNoise: '官方 springNoise：弹簧噪声（异步率）。\n调高：各固定点弹得更不同步、更不规则；\n调低：更整齐。\n官方：需要 2 个以上固定属性顶点才有差异。',
      springNormal: '官方 normalLimitRatio：相对法线方向的移动比例。\n调高：法线方向能走得更远（位移更圆）；\n调低：法线方向被压扁，更偏切向摆。\n和 limitDistance 合起来形成椭圆范围。',
      rotInterpolate: '官方 rotationalInterpolation（0~1）：活动 Transform 的旋转插值。\n0=朝父级转，0.5=中间，1=朝子级转；多个子级取平均；末端没有子级，永远朝父级。\n调高：更偏朝下一节；\n调低：更偏朝上一节。',
      rootRotation: '官方 rootRotation（0~1）：固定 Transform（根骨）的旋转插值。\n0=保持原姿势不转，0.5=中间，1=朝子级方向转；多个子骨取平均。\n调高：根骨跟着子骨倾斜，链从根部平滑过渡（根骨会离开原位）；\n调低：根骨钉在原姿势，弯曲集中到下一节。',
      rotLimit: '官方 rotationSpeedLimit（deg/s）：世界旋转速度上限。\n调高：允许更快的旋转传导；\n调低：超过上限就截断。',
      teleportDist: '官方 teleportDistance：判定为瞬移的距离，超过按 teleportMode（重置/保持）处理。\n调高：更不容易被判成瞬移；\n调低：更容易触发重置。',
      dampCurve: '官方 damping.useCurve：是否用曲线代替阻尼单值。\n=1：用曲线（根部到末端渐变），单值被覆盖；\n=0：用单值。',
      distCurve: '官方 distanceConstraint.stiffness.useCurve：是否用曲线代替结构刚度单值。\n=1：曲线生效，单值被覆盖；\n=0：用单值。',
      angleCurve: '官方 angleRestorationConstraint.stiffness.useCurve：是否用曲线代替回正刚度单值。\n=1：曲线生效，单值被覆盖；\n=0：用单值。',
      angleCurveTip: '官方 stiffness.curve 的第 2 个关键帧值：回正刚度在末端的倍率。\n调高：末端更硬；\n调低：末端更软。\n只有 angleCurve=1 才生效。',
      distCurveTip: '官方 distanceConstraint 曲线的第 2 个关键帧值：结构刚度在末端的倍率。\n调高：末端更硬；\n调低：末端更软。\n只有 distCurve=1 才生效。',
      dampCurveTip: '官方 damping 曲线的第 2 个关键帧值：阻尼在末端的倍率。\n调高：末端阻尼更大；\n调低：更小。\n只有 dampCurve=1 才生效。',
      radiusCurveTip: '官方 radius 曲线的第 2 个关键帧值：粒子半径在末端的倍率。\n调高：末端更粗；\n调低：更细。\n只有 radius 曲线的 useCurve=1 才生效。',
    }

    // 布料类型（clothType）：不是手感参数，是运行时的求解分支，写进包里那份
    // serializeData/clothSerializeData.clothType。2026-12-09 实测：
    //   · 只改预制体两份、资产包那份不动 → 游戏里看不出任何变化；
    //   · 资产包 + 预制体都改成 10 → 立刻出现上下弹跳。
    // 所以这个字段必须三份副本一起写（applyGrow 会按 copies 全写）。
    const CLOTH_TYPES = [
      {
        v: 10, name: '骨弹簧 BoneSpring',
        hint: '给骨骼加弹簧位移（官方说明里就是拿它做胸部晃动）：骨骼被带着上下压、左右摆；'
          + '上下形变来自骨骼位移、不是网格顶点。重力自动关闭、不支持自碰撞、连接固定线形。'
          + '绝大多数角色的胸部块是这一型。',
      },
      {
        v: 1, name: '骨链 BoneCloth',
        hint: '只旋转骨骼、没有弹簧位移：只有左右摆动，**没有上下形变**；'
          + '跳跃时动画会把胸抬起来，但物理不参与上下。左右乱摆、加了重力也不掉就是这个原因。',
      },
    ]
    const typeInfoOf = (v) => CLOTH_TYPES.find((t) => Number(t.v) === Number(v)) || null

    // 哪些参数在哪种布型下**不生效**（官方手册口径，2026-12-10）：
    //   骨弹簧 BoneSpring(10) 的 Limitations：重力自动关闭、无背挡、无自碰撞、
    //     Transform 连接固定 Line、碰撞模式固定 Point；
    //   骨链 BoneCloth(1)：官方「spring 只在固定属性点上生效，且目前只有 BoneSpring 有」，
    //     所以 springPower / springLimit / springNormal / springNoise 拖了不动。
    // 表里没有的键 = 两种布型都生效，保持可调。
    const PARAM_TYPE_OFF = {
      10: {
        summary: '重力、背挡、自碰撞、碰撞模式（骨弹簧官方 Limitations 全部不支持）',
        off: {
          gravity: '骨弹簧会自动关闭重力（官方 Limitations），改了不生效',
          gravityDirX: '同上：骨弹簧不使用重力',
          gravityDirY: '同上：骨弹簧不使用重力',
          gravityDirZ: '同上：骨弹簧不使用重力',
          gravityFalloff: '同上：骨弹簧不使用重力',
          backstop: '骨弹簧不支持背挡（官方 Limitations）',
          backstopRadius: '骨弹簧不支持背挡（官方 Limitations）',
          backstopDist: '骨弹簧不支持背挡（官方 Limitations）',
          selfMode: '骨弹簧不支持自碰撞（官方 Limitations）',
          selfThickness: '骨弹簧不支持自碰撞（官方 Limitations）',
          clothMass: 'clothMass 只用于相互碰撞，而骨弹簧不支持自/相互碰撞',
          colliderMode: '骨弹簧的碰撞模式固定为 Point（官方 Limitations），改不了',
        },
      },
      1: {
        summary: '弹簧四项（springPower / springLimit / springNormal / springNoise）：弹簧只对骨弹簧生效',
        off: {
          springPower: '官方：spring 只在固定属性顶点上生效，目前只有 BoneSpring 有 → 骨链拖了不动',
          springLimit: '同上：骨链没有弹簧位移，limitDistance 无效',
          springNormal: '同上：骨链没有弹簧位移，normalLimitRatio 无效',
          springNoise: '同上：骨链没有弹簧位移，springNoise 无效',
        },
      },
    }

    // 官方口径：字段路径 / 官方区间 / 官方默认 / 官方说明 / 官方备注（出处见 docs/PARAMS.md）
    const OFFICIAL = {
      blendWeight: ["blendWeight", "0~1", "1.0", "原始姿势与模拟结果的混合比例", ""],
      damping: ["damping (Curve)", "0~1", "0.05", "空气阻力", "曲线可用 damping.useCurve 接管"],
      gravity: ["gravity", "0~10", "5.0", "重力大小，方向见 gravityDirection", ""],
      distance: ["distanceConstraint.stiffness", "0~1", "1.0", "顶点与相连顶点之间保持恒定距离的刚度", "官方建议一般保持 1.0"],
      tether: ["tetherConstraint.distanceCompression", "0~1", "1.0", "顶点能靠近自身基准线起点的最大缩小限界（0=不缩小）", "官方建议 ≥0.8"],
      friction: ["colliderCollisionConstraint.friction", "官方 0~0.5 / 面板 0~1", "—", "摩擦力，动摩擦与静摩擦合用", "Range 只是检视面板限制，运行期不钳制"],
      attenuation: ["angleRestorationConstraint.velocityAttenuation", "0~1", "0.6", "回正过程中施加在顶点上的速度衰减", ""],
      smoothing: ["inertiaConstraint.movementInertiaSmoothing", "0~1", "—", "世界移动影响的平滑程度", ""],
      angleRestore: ["angleRestorationConstraint.stiffness", "0~1", "—", "角度回正的恢复力", "曲线可用 angleCurve 接管"],
      pose: ["animationPoseRatio", "0~1", "0.0", "初始姿势与动画姿势的混合比", ""],
      springPower: ["springConstraint.springPower", "0.001~0.2", "—", "弹簧强度", "官方区间 0.001~0.2"],
      springLimit: ["springConstraint.limitDistance", "未标注", "0.10", "粒子可离开原位置的最大距离", ""],
      springNormal: ["springConstraint.normalLimitRatio", "未标注", "1.0", "法线方向上的限制比例", ""],
      springNoise: ["springConstraint.springNoise", "未标注", "0.0", "弹簧噪声（细微抖动）", ""],
      bend: ["triangleBendingConstraint.stiffness", "0~1", "—", "三角弯曲/体积的恢复力", ""],
      moveLimit: ["inertiaConstraint.movementSpeedLimit", "m/s", "1.0", "世界移动速度制限", ""],
      particleLimit: ["inertiaConstraint.particleSpeedLimit", "m/s", "4.0", "粒子速度制限", ""],
      rotLimit: ["inertiaConstraint.rotationSpeedLimit", "deg/s", "360", "世界旋转速度制限", ""],
      teleportDist: ["inertiaConstraint.teleportDistance", "未标注", "0.5", "判定为瞬移的距离，超过则按 teleportMode 处理", ""],
      radius: ["radius (Curve)", "未标注", "0.02", "粒子半径", ""],
      inertiaWorld: ["inertiaConstraint.worldInertia", "0~1", "—", "世界移动影响", ""],
      inertiaLocal: ["inertiaConstraint.localInertia", "0~1", "—", "局部惯性影响", ""],
      wind: ["wind.influence", "0~2", "1.0", "风整体影响率（1.0=100%）", ""],
      gravityDirX: ["gravityDirection.x", "默认 0", "0", "重力世界方向分量", "整体默认 (0,-1,0)"],
      gravityDirY: ["gravityDirection.y", "默认 -1", "-1", "重力世界方向竖直分量", "整体默认 (0,-1,0)"],
      gravityDirZ: ["gravityDirection.z", "默认 0", "0", "重力世界方向前后分量", "整体默认 (0,-1,0)"],
      gravityFalloff: ["gravityFalloff", "0~1", "0", "初始姿势的重力衰减率：1.0=初始姿势重力变 0，0.0=任何姿势都 100% 重力", ""],
      angleGravityFalloff: ["angleRestorationConstraint.gravityFalloff", "0~1", "0", "回正的重力方向衰减", "官方注明：即使 gravity=0，这个衰减也会发生"],
      stabilizeTime: ["stablizationTimeAfterReset", "0~1", "0.1", "重置后的速度稳定时间（秒），抑制速度突变", ""],
      angleLimitUse: ["angleLimitConstraint.useAngleLimit", "bool", "关", "是否启用角度限制", ""],
      angleLimitAngle: ["angleLimitConstraint.limitAngle", "deg", "15", "限制角度（度）", ""],
      angleLimitStiff: ["angleLimitConstraint.stiffness", "0~1", "0.5", "角度限制的基准刚度", ""],
      selfMode: ["selfCollisionConstraint.selfMode", "0 或 2", "0", "0=None，2=FullMesh（点-三角 + 边-边 + 相交）", "1（PointPoint）已废弃"],
      selfThickness: ["selfCollisionConstraint.surfaceThickness", "默认 0.005", "0.005", "自碰撞厚度，双方厚度相加", "判定只用厚度，顶点半径不参与"],
      clothMass: ["selfCollisionConstraint.clothMass", "0~1", "0", "布料自身重量，越大越重", "避免小配件把大裙推下去"],
      colliderMode: ["colliderCollisionConstraint.mode", "0/1/2", "1", "0=None，1=Point，2=Edge", ""],
      colliderLimitDist: ["colliderCollisionConstraint.limitDistance", "默认 0.05", "0.05", "顶点被碰撞体推离原点的最大距离", "官方注明目前只有 BoneSpring 用到"],
      maxDistance: ["motionConstraint.maxDistance", "未标注", "0.3", "最大移动范围", "要配合 maxDistUse"],
      maxDistUse: ["motionConstraint.useMaxDistance", "bool", "关", "是否启用最大移动范围", ""],
      backstopRadius: ["motionConstraint.backstopRadius", "0.1~10", "10", "背挡球半径", ""],
      backstopDist: ["motionConstraint.backstopDistance", "未标注", "0", "顶点到背挡球的距离", ""],
      motionStiff: ["motionConstraint.stiffness", "0~1", "1.0", "背挡/最大位移的斥力强度", ""],
      windFrequency: ["wind.frequency", "0~2", "1", "摇晃周期，值越大周期越快", ""],
      windTurbulence: ["wind.turbulence", "0~2", "1", "湍流率", ""],
      windBlend: ["wind.blend", "0~1", "0.7", "正弦波与噪声波的混合率（0=正弦 1=噪声）", ""],
      windSync: ["wind.synchronization", "0~1", "0.7", "按基准线的同步率", ""],
      windDepth: ["wind.depthWeight", "0~1", "0", "深度影响率", ""],
      windMoving: ["wind.movingWind", "0~10", "0", "移动时的风速（m/s）", ""],
      rotInterpolate: ["rotationalInterpolation", "0~1", "0.5", "BoneCloth 中活动 Transform 的旋转插值：0=跟随父级，1=跟随子级（末端没有子级，永远跟随父级）", ""],
      angleCurveTip: ["angleRestorationConstraint.stiffness.curve.m_Curve[1].value", "0~1", "资源各异", "末端（t=1）处的倍率，实际回正力 = 数值 × 该倍率", "只有 angleCurve=1 才生效"],
      distCurveTip: ["distanceConstraint.stiffness.curve.m_Curve[1].value", "0~1", "资源各异", "末端处的结构刚度倍率", "只有 distCurve=1 才生效"],
      dampCurveTip: ["damping.curve.m_Curve[1].value", "0~1", "1.0", "末端处的阻尼倍率", "只有 dampCurve=1 才生效"],
      radiusCurveTip: ["radius.curve.m_Curve[1].value", "0~1", "1.0", "末端处的碰撞半径倍率", "只有 radius 曲线的 useCurve=1 才生效"],
      rootRotation: ["rootRotation", "0~1", "0.5", "固定 Transform（根骨）的旋转插值：0=保持原姿势不转，1=朝子级方向转（多个子骨取平均）", ""],
      springUse: ["springConstraint.useSpring", "bool", "开", "是否启用弹簧", ""],
      useAngleRestore: ["angleRestorationConstraint.useAngleRestoration", "bool", "开", "是否启用角度回正", ""],
      angleCurve: ["angleRestorationConstraint.stiffness.useCurve", "bool", "开", "为 1 时数值被曲线覆盖", ""],
      dampCurve: ["damping.useCurve", "bool", "关", "为 1 时阻尼数值被曲线覆盖", ""],
      distCurve: ["distanceConstraint.stiffness.useCurve", "bool", "关", "为 1 时结构刚度数值被曲线覆盖", ""],
      backstop: ["motionConstraint.useBackstop", "bool", "关", "是否启用背挡（防穿透）", ""],
    }

    const tooltipFor = (key) => {
      const s = SLIDER_BY_KEY[key]
      const off = OFFICIAL[key]
      const lines = []
      if (s) lines.push(s.label)
      if (off) {
        lines.push(`官方字段：${off[0]}`)
        lines.push(`官方区间：${off[1]}　官方默认：${off[2]}`)
        if (s) lines.push(`面板轨道：0~1 → ${s.min}~${s.max}（数字框显示真实值）`)
        lines.push('')
        lines.push(`官方说明：${off[3]}`)
        if (off[4]) lines.push(`官方备注：${off[4]}`)
      }
      if (TIPS[key]) {
        lines.push('')
        lines.push(`调参提示：${TIPS[key]}`)
      }
      return lines.join('\n')
    }

    const LABEL_KEY = 'cloth-studio.labels'
    function readLabels() {
      try { return JSON.parse(window.localStorage.getItem(LABEL_KEY) || '{}') } catch { return {} }
    }
    function writeLabels(map) {
      try { window.localStorage.setItem(LABEL_KEY, JSON.stringify(map)) } catch {}
    }

    const ROUTE = '/cloth-studio-dev'

    const SLIDERS = [
      { key: 'blendWeight', label: '物理占比 blendWeight', min: 0, max: 1, step: 0.01 },
      { key: 'damping', label: '阻尼 damping', min: 0, max: 1, step: 0.01 },
      { key: 'gravity', label: '重力 gravity', min: 0, max: 10, step: 0.1 },
      { key: 'distance', label: '连接刚度 distanceStiff', min: 0, max: 1, step: 0.005 },
      { key: 'tether', label: '回位压缩 tetherComp', min: 0, max: 1, step: 0.01 },
      { key: 'friction', label: '摩擦 friction', min: 0, max: 1, step: 0.01 },
      { key: 'attenuation', label: '回正速度衰减 velocityAtten', min: 0, max: 1, step: 0.01 },
      { key: 'smoothing', label: '世界影响平滑 worldSmooth', min: 0, max: 1, step: 0.01 },
      { key: 'angleRestore', label: '回正刚度 angleStiff', min: 0, max: 1, step: 0.01 },
      { key: 'pose', label: '动画姿态比 poseRatio', min: 0, max: 1, step: 0.01 },
      // ---- 2026-12-02 新增（官方文档 + 实测，见 physics/MANUAL.md）
      { key: 'springPower', label: '弹簧强度 springPower', min: 0.001, max: 0.2, step: 0.001 },
      { key: 'springLimit', label: '弹簧位移上限 limitDistance', min: 0, max: 1, step: 0.01 },
      { key: 'bend', label: '三角弯曲刚度 bendStiff', min: 0, max: 1, step: 0.01 },
      { key: 'wind', label: '风力影响 wind.influence', min: 0, max: 2, step: 0.01 },
      { key: 'moveLimit', label: '世界移动速度上限 m/s', min: 0, max: 20, step: 0.5 },
      { key: 'particleLimit', label: '粒子速度上限 m/s', min: 0, max: 30, step: 0.5 },
      { key: 'radius', label: '粒子半径 radius', min: 0, max: 0.2, step: 0.005 },
      { key: 'inertiaWorld', label: '世界影响 worldInertia', min: 0, max: 1, step: 0.01 },
      { key: 'inertiaLocal', label: '局部影响 localInertia', min: 0, max: 1, step: 0.01 },
      { key: 'springUse', label: '弹簧开关 springUse(0/1)', min: 0, max: 1, step: 1 },
      { key: 'useAngleRestore', label: '回正开关 useAngleRestore(0/1)', min: 0, max: 1, step: 1 },
      { key: 'angleCurve', label: '回正曲线开关(0/1)', min: 0, max: 1, step: 1 },
      // ---- 2026-12-03 补：解完 142 个叶子字段后挑出的手感缺口
      { key: 'gravityDirX', label: '重力方向 X', min: -1, max: 1, step: 0.01 },
      { key: 'gravityDirY', label: '重力方向 Y', min: -1, max: 1, step: 0.01 },
      { key: 'gravityDirZ', label: '重力方向 Z', min: -1, max: 1, step: 0.01 },
      { key: 'gravityFalloff', label: '初始姿势重力衰减', min: 0, max: 1, step: 0.01 },
      { key: 'angleGravityFalloff', label: '回正重力方向衰减', min: 0, max: 1, step: 0.01 },
      { key: 'stabilizeTime', label: '重置后稳定时间', min: 0, max: 1, step: 0.01 },
      { key: 'angleLimitUse', label: '角度限制开关(0/1)', min: 0, max: 1, step: 1 },
      { key: 'angleLimitAngle', label: '角度限制上限°', min: 0, max: 180, step: 1 },
      { key: 'angleLimitStiff', label: '角度限制刚度', min: 0, max: 1, step: 0.01 },
      { key: 'selfMode', label: '自碰撞模式(0关/2全网格)', min: 0, max: 2, step: 2 },
      { key: 'selfThickness', label: '表面厚度 surfaceThickness', min: 0, max: 0.1, step: 0.001 },
      { key: 'clothMass', label: '相互碰撞质量 clothMass', min: 0, max: 1, step: 0.01 },
      { key: 'colliderMode', label: '碰撞判定模式(0关/1点/2边)', min: 0, max: 2, step: 1 },
      { key: 'colliderLimitDist', label: '碰撞位移上限(仅骨弹簧)', min: 0, max: 0.5, step: 0.005 },
      { key: 'maxDistance', label: '最大移动范围 maxDistance', min: 0, max: 1, step: 0.01 },
      { key: 'backstopRadius', label: '背挡半径', min: 0.1, max: 10, step: 0.1 },
      { key: 'backstopDist', label: '背挡距离', min: 0, max: 1, step: 0.01 },
      { key: 'motionStiff', label: '背挡斥力 stiffness', min: 0, max: 1, step: 0.01 },
      { key: 'windFrequency', label: '风频率(越大越快)', min: 0, max: 2, step: 0.01 },
      { key: 'windTurbulence', label: '风湍流', min: 0, max: 2, step: 0.01 },
      { key: 'windBlend', label: '风混合(0正弦/1噪声)', min: 0, max: 1, step: 0.01 },
      { key: 'windSync', label: '基线同步 windSync', min: 0, max: 1, step: 0.01 },
      { key: 'windDepth', label: '深度权重 windDepth', min: 0, max: 1, step: 0.01 },
      { key: 'windMoving', label: '移动风速 m/s', min: 0, max: 10, step: 0.1 },
      { key: 'springNoise', label: '弹簧噪声', min: 0, max: 1, step: 0.01 },
      { key: 'springNormal', label: '法向位移比 normalLimitRatio', min: 0, max: 2, step: 0.01 },
      { key: 'rotLimit', label: '世界旋转速度上限°/s', min: 0, max: 720, step: 10 },
      { key: 'teleportDist', label: '传送判定距离 teleportDistance', min: 0, max: 5, step: 0.1 },
      { key: 'maxDistUse', label: '最大范围开关(0/1)', min: 0, max: 1, step: 1 },
      { key: 'dampCurve', label: '阻尼曲线开关(0/1)', min: 0, max: 1, step: 1 },
      { key: 'distCurve', label: '结构曲线开关(0/1)', min: 0, max: 1, step: 1 },
      { key: 'angleCurveTip', label: '回正曲线末端值', min: 0, max: 1, step: 0.01 },
      { key: 'distCurveTip', label: '结构曲线末端值', min: 0, max: 1, step: 0.01 },
      { key: 'dampCurveTip', label: '阻尼曲线末端值', min: 0, max: 1, step: 0.01 },
      { key: 'radiusCurveTip', label: '半径曲线末端值', min: 0, max: 1, step: 0.01 },
      { key: 'rotInterpolate', label: '链内旋转插值 rotInterpolation', min: 0, max: 1, step: 0.01 },
      { key: 'rootRotation', label: '根骨朝向跟随 rootRotation', min: 0, max: 1, step: 0.01 },
    ]

    const SLIDER_BY_KEY = {}
    for (const s of SLIDERS) SLIDER_BY_KEY[s.key] = s

    // 参数分组的唯一真源：每个 key 只出现一次（smoothing 只在「基础」组）
    // 预览的求解器真正用到的参数。没列进来的改了也不会动，
    // 面板上必须写清楚，不然用户会以为"改了没反应"是 bug。
    // 参数 → 求解器里"真的用上了"。2026-12-08 重写：把碰撞/惯性/风/角度限制
    // 这一批从"预览不模拟"变成真参与（以前 56 个里只有 20 个进模拟）。
    const SIM_KEYS = new Set([
      'blendWeight', 'damping', 'attenuation', 'gravity',
      'gravityDirX', 'gravityDirY', 'gravityDirZ',
      'springPower', 'springUse', 'springLimit', 'distance', 'bend',
      'tether', 'moveLimit',
      'pose', 'smoothing', 'angleRestore', 'friction', 'useAngleRestore',
      'maxDistance', 'maxDistUse',
      // 以下是这一轮接进来的（每个都能在预览里看到差别）
      'clothMass', 'inertiaLocal', 'inertiaWorld',
      'wind', 'windFrequency', 'windTurbulence', 'windBlend', 'windSync',
      'windDepth', 'windMoving', 'springNoise', 'springNormal',
      'radius', 'colliderLimitDist', 'selfThickness',
      'backstop', 'backstopRadius', 'backstopDist',
      'angleLimitUse', 'angleLimitAngle', 'angleLimitStiff',
      'motionStiff', 'rotLimit', 'teleportDist', 'stabilizeTime',
      'gravityFalloff', 'angleGravityFalloff', 'particleLimit',
      'rotInterpolate', 'rootRotation', 'selfMode', 'colliderMode',
      'angleCurveTip', 'distCurveTip', 'dampCurveTip', 'radiusCurveTip',
      'angleCurve', 'dampCurve', 'distCurve',
    ])

    // 这些在预览里是"近似"：方向对、幅度和游戏不一定一致（重力折成静态下垂、
    // 自碰撞只查邻居、惯性只按身体加速度反向推一把）。UI 上要和"真参与"区分开。
    const APPROX_KEYS = new Set([
      'gravity', 'gravityFalloff', 'angleGravityFalloff', 'rotInterpolate',
      'rootRotation', 'particleLimit', 'springNoise', 'springNormal',
      'windMoving', 'clothMass', 'inertiaLocal', 'inertiaWorld',
      'selfMode', 'colliderMode', 'colliderLimitDist', 'motionStiff',
      'backstopRadius', 'backstopDist', 'maxDistance', 'springLimit',
      'tether', 'pose', 'smoothing',
    ])
    const simBadge = (key) => {
      if (!SIM_KEYS.has(key)) {
        return h('em', {
          className: 'ct-nosim',
          title: '这一项还没接进 2D 求解器，调了在预览里看不到差别',
        }, '预览不模拟')
      }
      if (APPROX_KEYS.has(key)) {
        return h('em', {
          className: 'ct-nosim',
          title: '预览里是近似模型：趋势和游戏一致，绝对幅度不一定相同',
        }, '预览近似')
      }
      return null
    }

    const GROUPS = [
      { title: '基础', keys: [
        'blendWeight', 'damping', 'gravity', 'distance', 'tether',
        'friction', 'attenuation', 'smoothing', 'angleRestore', 'pose',
      ] },
      { title: '弹簧与弯曲', keys: ['springPower', 'springLimit', 'bend'] },
      { title: '惯性与碰撞', keys: [
        'moveLimit', 'particleLimit', 'rotLimit', 'teleportDist',
        'radius', 'inertiaWorld', 'inertiaLocal', 'wind',
      ] },
      { title: '重力与稳定', keys: [
        'gravityDirX', 'gravityDirY', 'gravityDirZ', 'gravityFalloff',
        'angleGravityFalloff', 'stabilizeTime',
      ] },
      { title: '角度限制', keys: ['angleLimitUse', 'angleLimitAngle', 'angleLimitStiff'] },
      { title: '自碰撞与碰撞距离', keys: [
        'selfMode', 'selfThickness', 'clothMass', 'colliderMode', 'colliderLimitDist',
      ] },
      { title: '最大范围与背挡', keys: ['maxDistance', 'backstopRadius', 'backstopDist', 'motionStiff'] },
      { title: '风细节', keys: [
        'windFrequency', 'windTurbulence', 'windBlend', 'windSync', 'windDepth', 'windMoving',
      ] },
      { title: '旋转控制', keys: ['springNoise', 'springNormal', 'rotInterpolate', 'rootRotation'] },
      { title: '曲线末端', keys: ['angleCurveTip', 'distCurveTip', 'dampCurveTip', 'radiusCurveTip'] },
      { title: '开关', keys: ['springUse', 'useAngleRestore', 'angleCurve', 'dampCurve', 'distCurve', 'backstop', 'maxDistUse'] },
    ]

    const CSS = `
.ct-page{width:100%;box-sizing:border-box;display:flex;flex-direction:column;gap:14px;padding:2px 2px 56px;color:var(--dsw-alias-label-primary,#1b1b1f);font-size:12px}
.ct-tiers{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));gap:10px}
.ct-tier{border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:10px;padding:10px 10px 8px;background:var(--dsw-alias-bg-layer-1,#fff);min-width:0}
.ct-tier-on{border-color:#6b7cff;box-shadow:0 0 0 1px #6b7cff inset}
.ct-tier-head{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:2px;font-size:13px}
.ct-tier-nums{display:flex;flex-wrap:wrap;gap:5px;margin-top:6px}
.ct-badge{font-size:11px;line-height:16px;padding:0 6px;border-radius:999px;background:#6b7cff;color:#fff}
.ct-part-on{background:#6b7cff;color:#fff;border-color:#6b7cff}
.ct-btn-quiet{background:transparent;color:var(--dsw-alias-text-2,#4a4a5a)}
.ct-curve{width:100%;height:148px;display:block;margin:8px 0 4px}
.ct-metrics{display:flex;flex-wrap:wrap;gap:6px}
.ct-metric{font-size:12px;line-height:20px;padding:0 8px;border-radius:999px;background:var(--dsw-alias-bg-layer-2,#f4f4f8);color:var(--dsw-alias-text-2,#4a4a5a)}
.ct-verdict{margin-top:8px;font-size:12.5px;line-height:18px;padding:7px 10px;border-radius:8px}
.ct-verdict-good{background:rgba(60,180,120,0.12);color:#217a4d}
.ct-verdict-warn{background:rgba(230,170,40,0.14);color:#8a5e00}
.ct-warn{background:rgba(230,170,40,0.16);color:#8a5e00;border:1px solid rgba(230,170,40,0.45);border-radius:6px;padding:6px 8px;font-size:12px;line-height:1.5;margin:0 0 8px}
.ct-verdict-bad{background:rgba(230,70,70,0.12);color:#a02020}
.ct-card{border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:12px;background:var(--dsw-alias-bg-layer-1,#fff);padding:14px 16px;box-sizing:border-box}
.ct-h1{margin:0 0 4px;font-size:16px;font-weight:600}
.ct-h2{margin:0 0 10px;font-size:13px;font-weight:600}
.ct-h3{margin:0;font-size:12px;font-weight:600}
.ct-sub{margin:0 0 12px;font-size:12px;line-height:1.6;color:var(--dsw-alias-label-secondary,#5a5a66)}
.ct-hint{color:var(--dsw-alias-label-secondary,#5a5a66);font-size:11px;line-height:1.5}
.ct-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr));gap:10px 16px;align-items:start}
.ct-field{display:flex;flex-direction:column;gap:4px;min-width:0}
.ct-nosim{font-style:normal;flex:none;white-space:nowrap;font-size:9px;line-height:11px;margin-left:0;padding:0 4px;border-radius:999px;background:var(--dsw-alias-bg-layer-2,#f0f0f5);color:var(--dsw-alias-label-secondary,#6a6a76)}
.ct-field>span{font-size:11px;color:var(--dsw-alias-label-secondary,#5a5a66)}
.ct-select,.ct-input,.ct-num{background:var(--dsw-alias-bg-base,#f6f6f8);color:inherit;border:1px solid var(--dsw-alias-border-l1,#d0d0d6);border-radius:8px;padding:4px 8px;font:inherit;min-width:0;box-sizing:border-box}
.ct-input,.ct-select{width:100%}
.ct-num{width:72px;flex:none;font-variant-numeric:tabular-nums;text-align:right}
.ct-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;min-width:0}
.ct-list{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(260px,100%),1fr));gap:2px 10px;max-height:260px;overflow:auto;margin:10px 0 0;padding:4px;border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:10px;background:var(--dsw-alias-bg-base,#f6f6f8)}
.ct-comp{display:flex;align-items:center;gap:8px;padding:4px 8px;border-radius:8px;min-width:0}
.ct-comp[data-active="true"]{background:var(--dsw-alias-bg-layer-1,#fff);box-shadow:inset 0 0 0 1px var(--dsw-alias-border-l1,#e8e8ee)}
.ct-comp>input[type=checkbox]{flex:none;margin:0;accent-color:var(--dsw-alias-brand-primary,#247bbf)}
.ct-comp-name{flex:1;min-width:0;background:none;border:0;padding:0;font:inherit;color:inherit;text-align:left;cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ct-comp[data-active="true"] .ct-comp-name{color:var(--dsw-alias-brand-primary,#247bbf);font-weight:600}
.ct-comp-suf{flex:none;font-size:11px;color:var(--dsw-alias-label-secondary,#5a5a66);font-variant-numeric:tabular-nums}
.ct-comp-type{flex:none;font-size:10px;line-height:16px;padding:0 5px;border-radius:8px;border:1px solid rgba(255,167,38,.45);color:#ffa726;background:rgba(255,167,38,.08)}
.ct-groups{display:flex;flex-direction:column;gap:14px}
.ct-import-run{border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:6px;padding:8px 10px;margin-top:8px;background:var(--dsw-alias-bg-l1,#fafafc)}
.ct-import-run-bar{height:4px;border-radius:2px;background:var(--dsw-alias-border-l1,#e8e8ee);overflow:hidden}
.ct-import-run-bar>i{display:block;height:100%;background:var(--dsw-alias-brand-primary,#4b6bfb);transition:width .12s linear}
.ct-import-run-text{margin-top:6px;font-size:12px;font-variant-numeric:tabular-nums}
.ct-import-done{border-left:3px solid var(--dsw-alias-brand-primary,#4b6bfb);padding:6px 0 6px 10px;margin-top:8px;font-size:12px}
.ct-import-done>b{font-size:13px}
.ct-btn-disabled{opacity:.5;pointer-events:none}
.ct-fold-head{display:flex;align-items:flex-start;gap:8px}
.ct-fold-main{flex:1 1 auto;min-width:0}
.ct-fold{border:1px solid var(--dsw-alias-border-l1,#e8e8ee);background:transparent;color:inherit;
  border-radius:6px;cursor:pointer;font-size:11px;line-height:1;padding:3px 7px;opacity:.65;flex:0 0 auto;margin-top:1px}
.ct-fold:hover{opacity:1}
.ct-card-folded{padding-bottom:8px}
.ct-card-folded .ct-fold-main > *{margin-bottom:0}
.ct-curves{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(180px,100%),1fr));gap:10px;margin-top:6px}
.ct-curve-box{border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:10px;padding:8px 10px 6px;background:var(--dsw-alias-bg-layer-1,#fff)}
.ct-curve-box[data-on="1"]{border-color:#6b7cff;box-shadow:0 0 0 1px #6b7cff inset}
.ct-curve-label{display:flex;justify-content:space-between;align-items:baseline;gap:6px;font-size:12px;margin-bottom:2px}
.ct-curve-on{display:flex;align-items:center;gap:4px;font-size:11px;cursor:pointer;opacity:.85}
.ct-curve-on input{margin:0;width:12px;height:12px;accent-color:var(--dsw-alias-brand-primary,#247bbf)}
.ct-curve-edit{display:flex;align-items:center;flex-wrap:wrap;gap:4px 6px;margin-top:4px}
.ct-curve-edit .ct-num{width:60px}
.ct-curve-kf{display:inline-flex;align-items:center;gap:3px;padding-left:6px;
  border-left:1px solid var(--dsw-alias-border-subtle,rgba(128,128,128,.2))}
.ct-curve-kf .ct-num{width:52px}
.ct-group{border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:12px;background:var(--dsw-alias-bg-base,#f6f6f8);padding:12px 14px;box-sizing:border-box;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));gap:10px 16px;align-items:start}
.ct-group-head{grid-column:1/-1;display:flex;align-items:center;gap:8px;margin-bottom:2px;cursor:pointer;user-select:none;border-radius:8px;padding:2px 4px;margin-left:-4px;margin-right:-4px}
.ct-group-head:hover{background:rgba(148,163,184,.12)}
.ct-caret{width:12px;flex:none;text-align:center;font-size:11px;opacity:.65}
.ct-group-head .ct-h3{flex:none}
.ct-group-head .ct-hint{flex:1}
.ct-group-folded{padding-bottom:10px}
.ct-param{display:flex;flex-direction:column;gap:4px;min-width:0}
.ct-param-tools{display:flex;align-items:center;gap:4px}
.ct-reset{width:20px;height:20px;padding:0;line-height:18px;border-radius:6px;border:1px solid var(--dsw-alias-border-l1,#e8e8ee);background:transparent;color:inherit;cursor:pointer;font-size:12px;opacity:.55}
.ct-reset:hover:not(:disabled){opacity:1;border-color:#6b7cff;color:#6b7cff}
.ct-reset:disabled{opacity:.18;cursor:default}
.ct-param[data-default="0"] label{color:#6b7cff}
.ct-param[data-off="1"]{opacity:.55}
.ct-param[data-off="1"] .ct-param-ctl input{filter:grayscale(1)}
.ct-off-badge{font-style:normal;font-size:10.5px;line-height:14px;padding:0 5px;border-radius:999px;
  background:#ececf2;color:#6a6a7a;white-space:nowrap}
.ct-off-note{margin-top:4px;color:#8a5e00}
.ct-param-top{display:flex;align-items:baseline;justify-content:space-between;gap:8px;min-width:0}
.ct-param-top label{display:flex;align-items:center;gap:6px;font-size:11.5px;
  color:var(--dsw-alias-label-secondary,#5a5a66);cursor:help;min-width:0;flex:1 1 auto}
.ct-param-top label .ct-pname{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.ct-param-ctl{display:flex;align-items:center;gap:8px;min-width:0}
.ct-param-ctl input[type=range]{flex:1;min-width:0;accent-color:var(--dsw-alias-brand-primary,#247bbf)}
.ct-tags{display:flex;flex-wrap:wrap;gap:6px}
.ct-part{display:inline-flex;align-items:baseline;gap:6px;padding:3px 10px;border-radius:999px;border:1px solid var(--dsw-alias-border-l1,#d0d0d6);background:var(--dsw-alias-bg-layer-1,#fff);color:inherit;font:inherit;cursor:pointer}
.ct-part:hover{border-color:var(--dsw-alias-brand-primary,#247bbf)}
.ct-budget-top{display:flex;align-items:baseline;justify-content:space-between;gap:8px}
.ct-points{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.ct-points[data-ok="true"]{color:var(--dsw-alias-state-success-primary,#2e7d32)}
.ct-points[data-ok="false"]{color:var(--dsw-alias-state-error-primary,#c0392b)}
.ct-blocks{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));gap:2px 14px;margin-top:8px;font-variant-numeric:tabular-nums}
.ct-block{display:flex;flex-wrap:wrap;gap:8px;align-items:baseline;color:var(--dsw-alias-label-secondary,#5a5a66);min-width:0}
.ct-block b{font-weight:600}
.ct-block[data-ok="false"] b{color:var(--dsw-alias-state-error-primary,#c0392b)}
.ct-block[data-ok="true"] b{color:var(--dsw-alias-state-success-primary,#2e7d32)}
.ct-actions{display:flex;flex-wrap:wrap;gap:8px}
.ct-check{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--dsw-alias-text-2,#4a4a5a);cursor:pointer;user-select:none;padding:4px 8px;border:1px solid var(--dsw-alias-border-1,rgba(0,0,0,.12));border-radius:6px}
.ct-check input{margin:0;cursor:pointer}
.ct-btn{padding:5px 14px;border-radius:8px;border:1px solid var(--dsw-alias-border-l1,#d0d0d6);background:var(--dsw-alias-bg-layer-1,#fff);color:inherit;cursor:pointer;font:inherit}
.ct-btn:hover:not(:disabled){border-color:var(--dsw-alias-brand-primary,#247bbf)}
.ct-btn[data-primary="true"]{background:var(--dsw-alias-brand-primary,#247bbf);border-color:var(--dsw-alias-brand-primary,#247bbf);color:#fff}
.ct-btn:disabled{opacity:.5;cursor:default}
.ct-status{color:var(--dsw-alias-label-secondary,#5a5a66);white-space:pre-wrap;word-break:break-word;font-size:11.5px;line-height:1.6}
.ct-err{color:var(--dsw-alias-state-error-primary,#c0392b)}
/* ---- 宽窗口：设置页那栏太窄，改到悬浮大窗里调 ---- */
.ct-rail{display:flex;flex-direction:column;align-items:center;gap:2px;border:0;background:transparent;color:var(--dsw-alias-label-secondary,#5a5a66);cursor:pointer;padding:4px 6px;border-radius:8px;font-size:10px;line-height:1.1}
.ct-rail:hover{background:var(--dsw-alias-bg-layer-2,#f0f0f5);color:var(--dsw-alias-label-primary,#1b1b1f)}
.ct-rail-on{color:var(--dsw-alias-brand-primary,#247bbf)}
.ct-rail-ico{font-size:15px;line-height:1}
.ct-rail-dot{width:4px;height:4px;border-radius:50%;background:var(--dsw-alias-brand-primary,#247bbf)}
.ct-modal-backdrop{pointer-events:auto;position:fixed;inset:0;z-index:80;background:rgba(12,12,22,.45);display:flex;align-items:center;justify-content:center;padding:16px;box-sizing:border-box}
.ct-modal{width:min(1360px,96vw);height:92vh;display:flex;flex-direction:column;background:var(--dsw-alias-bg-layer-1,#fff);border:1px solid var(--dsw-alias-border-l1,#e6e6ee);border-radius:14px;box-shadow:0 24px 72px rgba(0,0,0,.35);overflow:hidden}
.ct-modal-head{display:flex;align-items:center;gap:10px;padding:10px 16px;border-bottom:1px solid var(--dsw-alias-border-l1,#ececf2);flex:none}
.ct-modal-title{font-size:14px;font-weight:600}
.ct-page.ct-with-preview{display:grid;grid-template-columns:minmax(340px,44%) 1fr;gap:12px;align-items:start}
.ct-page.ct-with-preview>.ct-preview-card{grid-column:1;grid-row:1/span 60;position:sticky;top:8px;max-height:calc(100vh - 16px);overflow-y:auto;overscroll-behavior:contain;box-sizing:border-box}
.ct-page.ct-with-preview>.ct-card:not(.ct-preview-card){grid-column:2}
.ct-preview-wrap{position:relative;border-radius:10px;overflow:hidden;border:1px solid rgba(148,163,184,.25);margin-top:8px;background:linear-gradient(180deg,rgba(30,41,59,.55),rgba(15,23,42,.55))}
.ct-preview-canvas{width:100%;height:min(54vh,520px);display:block;cursor:grab}
.ct-preview-canvas:active{cursor:grabbing}
.ct-preview-err{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--dsw-alias-state-error-primary,#b3261e);font-size:12px;padding:12px;text-align:center;pointer-events:none;line-height:1.5}
.ct-preview-bar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-top:6px}
.ct-btn-mini{padding:1px 7px;font-size:11px;line-height:18px}
.ct-btn-file{display:inline-flex;align-items:center;cursor:pointer}
.ct-confirm{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:10px;padding:8px 10px;border:1px solid var(--dsw-alias-border-l1,#e8e8ee);border-radius:10px;background:var(--dsw-alias-bg-sub,#f1f1f4);font-size:12px}
.ct-confirm span{flex:1;min-width:180px;opacity:.85}
.ct-btn.ct-danger{color:var(--dsw-alias-state-error-primary,#c0392b);border-color:var(--dsw-alias-state-error-primary,#c0392b)}
.ct-diff{margin:8px 0 2px;padding:8px 10px;border-radius:8px;
  border:1px solid var(--dsw-alias-border-subtle,rgba(128,128,128,.25));
  background:var(--dsw-alias-bg-subtle,rgba(128,128,128,.06));}
.ct-diff-head{display:flex;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap}
.ct-diff-table{width:100%;border-collapse:collapse;font-size:11px;font-variant-numeric:tabular-nums}
.ct-diff-table th{text-align:left;font-weight:600;opacity:.7;padding:2px 6px;
  border-bottom:1px solid var(--dsw-alias-border-subtle,rgba(128,128,128,.25))}
.ct-diff-table td{padding:2px 6px;border-bottom:1px solid var(--dsw-alias-border-subtle,rgba(128,128,128,.12))}
.ct-diff-table tr:last-child td{border-bottom:0}
.ct-diff-dirty td{color:var(--dsw-alias-state-warning-primary,#9a6a00)}
.ct-unsaved{font-style:normal;font-size:9px;line-height:11px;padding:0 3px;border-radius:3px;flex:none;
  color:var(--dsw-alias-state-warning-primary,#9a6a00);border:1px solid currentColor;opacity:.9;
  white-space:nowrap;letter-spacing:0}
.ct-btn-mini[data-on="1"]{background:rgba(36,123,191,.14);border-color:var(--dsw-alias-brand-primary,#247bbf);color:inherit;font-weight:600}
.ct-preview-amp{width:110px}
.ct-preview-warn+.ct-legend{margin-top:6px}
@media (max-width: 980px){
  .ct-page.ct-with-preview{grid-template-columns:1fr}
  .ct-page.ct-with-preview>.ct-preview-card{grid-column:1;grid-row:auto;position:static;max-height:none;overflow:visible}
  .ct-page.ct-with-preview>.ct-card:not(.ct-preview-card){grid-column:1}
  .ct-preview-canvas{height:min(42vh,380px)}
}
.ct-legend{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.ct-legend-item{display:inline-flex;align-items:center;gap:5px;padding:1px 7px;border-radius:6px;border:1px solid rgba(148,163,184,.3);background:transparent;color:inherit;font-size:11px;cursor:pointer;opacity:.45}
.ct-legend-item[data-on="1"]{opacity:1}
.ct-legend-item[data-active="1"]{border-color:rgba(56,189,248,.8);background:rgba(56,189,248,.14)}
.ct-legend-item i{width:8px;height:8px;border-radius:50%;display:inline-block}
.ct-preview-warn{margin-top:8px;padding:6px 9px;border-radius:6px;font-size:11px;line-height:1.5;color:inherit;background:rgba(245,158,11,.12);border:1px solid rgba(245,158,11,.45);border-left-width:3px}
.ct-modal-body{flex:1;overflow:auto;padding:14px 16px 22px;box-sizing:border-box}
.ct-modal-body .ct-page{padding-bottom:24px}
.ct-modal-sm{width:min(760px,94vw);height:auto;max-height:86vh}
.ct-set-backdrop{z-index:120}
.ct-set-tab{margin:10px 0 14px;padding:10px 12px;border:1px solid var(--dsw-alias-border-l1,#e8e8f0);border-radius:10px}
.ct-chip{font-size:12px;padding:2px 10px;border-radius:999px;border:1px solid rgba(128,128,128,.3);background:transparent;cursor:pointer;color:inherit}
.ct-chip[data-on="1"]{background:rgba(74,123,208,.18);border-color:#4a7bd0}
.ct-chip b{font-weight:600;opacity:.65;margin-left:4px}
.ct-set-tab .ct-field{margin-top:6px}
.ct-checks{margin-top:10px;display:flex;flex-direction:column;gap:4px}
.ct-check{display:flex;gap:8px;align-items:baseline;font-size:12px;padding:4px 8px;border-radius:6px;background:var(--dsw-alias-bg-layer-2,#f6f6fa)}
.ct-check[data-ok="0"]{background:rgba(230,70,70,.08)}
.ct-check b{color:#2f9e44}
.ct-check[data-ok="0"] b{color:#e03131}
.ct-btn-primary{background:var(--dsw-alias-brand-primary,#247bbf);color:#fff;border-color:transparent}
.ct-btn-primary:hover{filter:brightness(1.06)}
.ct-crash{border-color:var(--dsw-alias-state-error-primary,#e07070);background:rgba(230,70,70,0.06)}
.ct-diag{margin-top:8px;font-size:12px;color:var(--dsw-alias-label-secondary,#5a5a66)}
.ct-diag summary{cursor:pointer;user-select:none}
.ct-diag-pre{max-height:300px;overflow:auto;margin:6px 0 0;padding:8px 10px;border-radius:8px;background:var(--dsw-alias-bg-layer-2,#f4f4f8);font-size:11px;line-height:1.5;white-space:pre-wrap;word-break:break-all}
/* 首次初始化：整屏盖住，别让人在"没有数据"的界面上瞎点 */
.ct-init-mask{position:fixed;inset:0;z-index:2147483000;display:flex;align-items:center;justify-content:center;background:rgba(6,8,12,.78);backdrop-filter:blur(2px)}
.ct-init-card{width:min(660px,92vw);padding:26px 28px;border-radius:14px;border:1px solid rgba(255,255,255,.12);background:var(--dsw-alias-bg-layer-1,#14171d);color:var(--dsw-alias-label-primary,#e8ecf3);box-shadow:0 24px 70px rgba(0,0,0,.6);font-size:13px}
.ct-init-title{font-size:20px;font-weight:600;margin-bottom:8px}
.ct-init-sub{opacity:.75;line-height:1.7;margin-bottom:18px}
.ct-init-bar{height:8px;border-radius:4px;background:rgba(255,255,255,.12);overflow:hidden;margin-bottom:12px}
.ct-init-bar-in{height:100%;border-radius:4px;background:linear-gradient(90deg,#3b82f6,#22d3ee);transition:width .5s ease}
.ct-init-stage{font-weight:600;margin-bottom:6px}
.ct-init-error{margin-bottom:16px;padding:9px 12px;border-radius:8px;font-size:12.5px;line-height:1.6;background:rgba(232,72,72,.12);border:1px solid rgba(232,72,72,.35);color:#ffb4b4}
.ct-init-error-hint{margin-top:6px;opacity:.75;font-size:12px}
.ct-init-log{min-height:18px;margin-bottom:16px;font-family:ui-monospace,Consolas,monospace;font-size:12px;opacity:.65;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ct-init-x{position:absolute;top:10px;right:12px;width:28px;height:28px;line-height:1;padding:0;border-radius:8px;border:1px solid rgba(255,255,255,.16);background:transparent;color:inherit;font-size:18px;cursor:pointer;opacity:.7}
.ct-init-x:hover{opacity:1;background:rgba(255,255,255,.08)}
.ct-init-card{position:relative}
.ct-init-bar-ind{height:100%;width:100%;background:repeating-linear-gradient(90deg,rgba(59,130,246,.35) 0 14px,rgba(34,211,238,.65) 14px 28px);background-size:56px 100%;animation:ctInitMove 1s linear infinite}
@keyframes ctInitMove{from{background-position:0 0}to{background-position:56px 0}}
.ct-init-detected{display:flex;flex-direction:column;gap:4px;margin:0 0 12px}
.ct-init-detected-item{text-align:left;padding:7px 10px;border-radius:8px;cursor:pointer;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.04);color:inherit;font-size:12px}
.ct-init-detected-item:hover{background:rgba(59,130,246,.18)}
.ct-init-checks{display:flex;flex-direction:column;gap:3px;margin:0 0 10px;font-size:12px}
.ct-init-check{opacity:.9}
.ct-init-check[data-ok="0"]{color:#ff8080}
.ct-init-actions{display:flex;gap:10px;margin-bottom:12px}
.ct-init-tip{font-size:12px;opacity:.55;line-height:1.6}
`

    // 只读请求被"后台正忙"顶回来时自动重试：面板一次会并发发十几个请求，
    // 队列满时连 configGet 都会失败，界面就显示成"配置被清空了"。
    const RETRY_ON_BUSY = new Set([
      'configGet', 'state', 'components', 'bone', 'fileValues', 'draftLoad',
      'curves', 'curveDump', 'predict', 'budget', 'prefetch', 'list', 'initStatus',
    ])

    async function call(payload, external, _retry) {
      const label = String((payload && payload.action) || '?')
      const trace = currentTrace
      const started = Date.now()
      crumb('call', { action: label, char: payload && payload.char })
      // 只记动作，不记整个 groups：日志要能读，也不要被一串浮点淹掉
      const digest = {}
      if (payload) {
        for (const key of ['char', 'install', 'dry']) if (key in payload) digest[key] = payload[key]
        if (Array.isArray(payload.targets)) digest.targets = payload.targets.length
        if (payload.groups) digest.groups = Object.keys(payload.groups).length
      }
      const controller = new AbortController()
      const timer = setTimeout(() => controller.abort(), 180000)
      try {
        const response = await fetch(ROUTE, {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ ...payload, trace }),
          signal: external || controller.signal,
        })
        const text = await response.text()
        let value
        try {
          value = JSON.parse(text)
        } catch {
          pushLog('error', `接口返回不是 JSON`, { action: label, status: response.status, head: text.slice(0, 160) })
          return { ok: false, error: `接口返回异常(${response.status}): ${text.slice(0, 200)}` }
        }
        const ms = Date.now() - started
        if (value && value.trace) currentTrace = String(value.trace)   // 跟宿主对齐
        if (value && value.ok === false
            && RETRY_ON_BUSY.has(label) && /后台正忙/.test(String(value.error || ''))
            && (_retry || 0) < 3) {
          const wait = 400 * Math.pow(2, _retry || 0)
          await new Promise((r) => setTimeout(r, wait))
          return call(payload, external, (_retry || 0) + 1)
        }
        if (value && value.ok === false) {
          pushLog('error', `← ${label} 失败 ${ms}ms`, {
            error: value.error, where: value.where || value.trace_id || null,
          })
          crumb('call-fail', { action: label, error: String(value.error || '').slice(0, 120) })
        } else if (label !== 'budget' || ms > 500) {
          pushLog('info', `← ${label} ${ms}ms`, { ok: true, ...digest })
        } else {
          crumb('call-ok', { action: label, ms })
        }
        return value
      } catch (error) {
        const ms = Date.now() - started
        if (error.name === 'AbortError') {
          pushLog('warn', `${label} 超时/取消 ${ms}ms`, digest)
          return { ok: false, error: '请求超时或已取消' }
        }
        await reportError('fetch', error, { action: label, ms, digest })
        return { ok: false, error: `请求失败: ${error.message}` }
      } finally {
        clearTimeout(timer)
      }
    }

    function paramsOf(component) {
      const out = {}
      for (const s of SLIDERS) out[s.key] = component.params[s.key] ?? 0
      out.backstop = component.params.backstop ?? 0
      return out
    }

    // ---------------------------------------------------------------- 参数导入导出
    // 文件格式（version 1）：
    // { tool, version, exportedAt, chars: [ { char, components: [ { name, suffix, params } ] } ] }
    // 只存数值/布尔参数；导入时和"文件里的值"比对，只把不一样的键当作改动，
    // 这样导入不会平白把整张表标成"已修改"。
    // v2：组件里多了 curves（曲线原本完全没进导入导出 —— 用户实测发现的缺口）
    // 面板上的曲线改动叠在文件值上 → 导出/导入用同一份"实际值"
    const mergeCurveList = (list, draft) => (list || []).map((c) => {
      const e = (draft || {})[c.key]
      if (!e) return c
      return {
        key: c.key,
        value: e.value !== undefined ? e.value : c.value,
        useCurve: e.useCurve !== undefined ? (e.useCurve ? 1 : 0) : (c.useCurve ? 1 : 0),
        keys: (c.keys || []).map((k, i) => {
          const one = (e.keys || {})[i] || {}
          return { t: one.t !== undefined ? one.t : k.t, v: one.v !== undefined ? one.v : k.v }
        }),
      }
    })

    // 面板在页面上有两个实例：侧边栏的 Section，和大窗口里的 Section。
    // 它们各有自己的 edits 状态、各自 1.2 秒自动落盘 —— 实测清掉一个，
    // 另一个立刻把旧值写回服务端，"未写入"永远清不掉。
    // 所以清草稿要广播：所有实例一起丢（同页用订阅，跨标签页用 storage 事件）。
    const draftResetSubs = new Set()
    const DRAFT_RESET_KEY = 'cloth-studio.draftReset'
    const onDraftReset = (fn) => {
      draftResetSubs.add(fn)
      return () => { draftResetSubs.delete(fn) }
    }
    const sigDraftReset = () => {
      try { window.localStorage.setItem(DRAFT_RESET_KEY, String(Date.now())) } catch { /* ignore */ }
      for (const fn of [...draftResetSubs]) {
        try { fn() } catch { /* 一个实例坏不该拖垮别的 */ }
      }
    }

    // 一条导入曲线和文件里的曲线是否一样（和 curveDiff 一个口径，只是这里是"整条")
    const sameCurveAs = (x, o) => {
      if ((x.useCurve ? 1 : 0) !== (o.useCurve ? 1 : 0)) return false
      if (x.value !== null && !numEq(x.value, o.value)) return false
      const ks = o.keys || []
      if (x.keys.length !== ks.length && x.keys.length) return false
      for (let i = 0; i < x.keys.length; i++) {
        const a = x.keys[i]
        const b2 = ks[i] || {}
        if (!numEq(a.t, b2.t) || !numEq(a.v, b2.v)) return false
      }
      return true
    }

    const EXPORT_VERSION = 2

    // 曲线 → 只留会写进文件的那几个字段（inSlope/outSlope 不动，不带）
    const packCurves = (list) => (list || []).map((c) => ({
      key: c.key,
      value: c.value === undefined ? null : c.value,
      useCurve: c.useCurve ? 1 : 0,
      keys: (c.keys || []).map((k) => ({ t: k.t, v: k.v })),
    }))

    // 导入时把曲线条目洗一遍：认不出的丢掉，别让脏 JSON 把面板弄崩
    const parseCurves = (list) => {
      if (!Array.isArray(list)) return []
      const out = []
      for (const c of list) {
        if (!c || typeof c.key !== 'string' || !c.key) continue
        const keys = Array.isArray(c.keys)
          ? c.keys.filter((k) => k && Number.isFinite(Number(k.t)) && Number.isFinite(Number(k.v)))
            .map((k) => ({ t: Number(k.t), v: Number(k.v) }))
          : []
        out.push({
          key: c.key,
          value: Number.isFinite(Number(c.value)) ? Number(c.value) : null,
          useCurve: c.useCurve ? 1 : 0,
          keys,
        })
      }
      return out
    }
    const packExport = (blocks) => ({
      tool: 'cloth-studio',
      version: EXPORT_VERSION,
      exportedAt: new Date().toISOString().slice(0, 19),
      chars: blocks,
    })
    const parseExport = (text) => {
      let data
      try { data = JSON.parse(text) } catch { throw new Error('不是合法的 JSON') }
      if (!data || typeof data !== 'object') throw new Error('文件内容不是对象')
      if (!Array.isArray(data.chars)) throw new Error('缺 chars 数组，不像是布料参数文件')
      const chars = data.chars.filter((b) => b && typeof b.char === 'string' && Array.isArray(b.components))
      if (!chars.length) throw new Error('文件里没有可用的角色块')
      return { version: Number(data.version) || 0, chars }
    }
    // 模块级的"算不算同一个值"：文件里的数是 float32（0.48 → 0.47999998927116394），
    // 面板/导入是 double（0.48）。严格 !== 会把这类值全算成"改动"，
    // 于是"未写入"计数永远清不掉、安装时还会多发一堆没必要的请求。
    const numEq = (a, b) => {
      if (typeof a === 'boolean' || typeof b === 'boolean') return Boolean(a) === Boolean(b)
      if (typeof a !== 'number' || typeof b !== 'number') return a === b
      const d = Math.abs(a - b)
      return d <= 1e-6 || d <= Math.abs(b) * 1e-5
    }
    const diffEdits = (base, imported) => {
      const out = {}
      for (const [k, v] of Object.entries(imported || {})) {
        if (typeof v !== 'number' && typeof v !== 'boolean') continue
        if (!numEq(base[k], v)) out[k] = v
      }
      return out
    }
    // *CurveTip 和曲线末帧是**同一个字段**（Tip 就是 m_Curve[last].value）。
    // 两边各自存草稿就会互相打架：装了 Tip、曲线帧还留着旧值，角标永远挂"未写入"。
    // 所以改一侧就同步另一侧。
    const CURVE_OF_TIP = {
      dampCurveTip: 'damping', distCurveTip: 'distance',
      angleCurveTip: 'angleRestore', radiusCurveTip: 'radius',
    }
    // 面板有两个实例（设置页一栏 + 宽窗口浮层），各自一份 edits/curveEdits 内存状态。
    // 一个实例清草稿，另一个的"保存草稿"effect 会把自己的旧状态写回 localStorage，
    // 于是重开页面又冒出"未写入"。清草稿必须广播给所有实例。
    const WIPE_EVENT = 'cloth-studio:wipe'
    const broadcastWipe = () => {
      try { window.dispatchEvent(new Event(WIPE_EVENT)) } catch { /* ignore */ }
    }
    const importKey = (id) => `cloth-studio.import.${id}`
    // 面板里改过但还没应用的参数：按角色落盘，重载插件 / 关掉面板再打开都不丢
    const editsKey = (id) => `cloth-studio.edits.${id}`

    // ---- 大窗口：设置页那一栏太窄，用一个悬浮全屏层来调参 ----
    // 用模块级小 store 让"侧边按钮"和"窗口"共享开关状态（两处是独立注册的）
    const uiStore = { open: false, subs: new Set() }
    const setWindowOpen = (v) => {
      if (uiStore.open === v) return
      uiStore.open = v
      for (const f of [...uiStore.subs]) f()
    }
    const useWindowOpen = () => {
      const [v, setV] = useState(uiStore.open)
      useEffect(() => {
        const f = () => setV(uiStore.open)
        uiStore.subs.add(f)
        return () => { uiStore.subs.delete(f) }
      }, [])
      return v
    }

    function SideButton(props) {
      const open = useWindowOpen()
      const wide = !!(props && props.wide)
      return h('button', {
        className: 'ct-rail' + (open ? ' ct-rail-on' : ''),
        title: '布料工作台（测试）',
        onClick: () => setWindowOpen(!open),
      },
        h('span', { className: 'ct-rail-ico' }, '◈'),
        wide ? h('span', { className: 'ct-rail-txt' }, '工作台') : null,
        open ? h('span', { className: 'ct-rail-dot' }) : null)
    }


    // ---------------------------------------------------------------- 设置窗口
    // 游戏路径 / 缓存目录 / AES Key / 工具路径：全部存在本机 local.config.json，
    // 不进仓库；密钥只回尾 4 位。
    function SettingsModal(props) {
      const open = props.open
      const onClose = props.onClose
      const [cfg, setCfg] = useState(null)
      const [form, setForm] = useState({})
      const [keyDraft, setKeyDraft] = useState('')
      const [busy, setBusy] = useState(false)
      const [checks, setChecks] = useState(null)
      const [note, setNote] = useState('')
      // 设置页也要知道初始化状态：以前这里只有一个死按钮「开始初始化」，
      // 点完正在跑、跑完了都还写着"开始初始化"，看着像点了没反应（实测）。
      const [initSnap, setInitSnap] = useState(null)
      useEffect(() => {
        if (!open) return undefined
        let alive = true
        let timer = null
        const tick = async () => {
          let st = null
          try { st = await call({ action: 'initStatus' }) } catch { /* 宿主还没起来 */ }
          if (!alive) return
          if (st && st.ok) setInitSnap(st)
          timer = setTimeout(tick, 2000)
        }
        tick()
        return () => { alive = false; if (timer) clearTimeout(timer) }
      }, [open])

      const loadCfg = useCallback(async () => {
        setBusy(true)
        try {
          const res = await call({ action: 'configGet' })
          if (!res.ok) { setNote(`读配置失败：${res.error || '未知'}`); return }
          setCfg(res.config)
          setForm({
            gameDir: res.config.gameDir || '',
            launcherDir: res.config.launcherDir || '',
            cacheDir: res.config.cacheDir || '',
            glbDir: res.config.glbDir || '',
            python: res.config.python || '',
            pythonPath: res.config.pythonPath || '',
            scanNodes: String(res.config.scanNodes ?? 50),
            scanNodeMax: String(res.config.scanNodeMax ?? 500000),
            indexFill: res.config.indexFill || 'slow',
          })
          setKeyDraft('')
        } catch (e) {
          setNote(`读配置出错：${e.message}`)
        } finally { setBusy(false) }
      }, [])

      useEffect(() => { if (open) { setChecks(null); setNote(''); loadCfg() } }, [open, loadCfg])


      const save = useCallback(async () => {
        setBusy(true); setNote('')
        try {
          const patch = { ...form }
          if (keyDraft.trim()) patch.unityCnKey = keyDraft.trim()
          const res = await call({ action: 'configSet', patch })
          if (!res.ok) { setNote(`保存失败：${res.error || '未知'}`); return }
          setCfg(res.config)
          setKeyDraft('')
          setNote(res.warn || '已保存（路径/密钥立即生效；python 路径要重启插件）')
        } catch (e) {
          setNote(`保存出错：${e.message}`)
        } finally { setBusy(false) }
      }, [form, keyDraft])

      const test = useCallback(async () => {
        setBusy(true); setNote(''); setChecks(null)
        try {
          const res = await call({ action: 'configTest' })
          setChecks(res.checks || [])
          setNote(res.ok ? '全部通过' : '有项目没通过，按下面提示改')
        } catch (e) {
          setNote(`测试出错：${e.message}`)
        } finally { setBusy(false) }
      }, [])

      if (!open) return null
      const field = (label, key, hint) => h('div', { className: 'ct-field', key }, 
        h('span', null, label),
        h('input', {
          className: 'ct-input',
          value: form[key] || '',
          placeholder: hint || '',
          onChange: (e) => setForm((cur) => ({ ...cur, [key]: e.target.value })),
        }))

      const tab = (title, body) => h('div', { className: 'ct-set-tab', key: title },
        h('div', { className: 'ct-h3' }, title), body)

      return h('div', {
        className: 'ct-modal-backdrop ct-set-backdrop',
        onClick: (e) => { if (e.target === e.currentTarget) onClose() },
      },
        h('div', { className: 'ct-modal ct-modal-sm', role: 'dialog', 'aria-label': '设置' },
          h('div', { className: 'ct-modal-head' },
            h('div', { className: 'ct-modal-title' }, '设置'),
            h('button', { className: 'ct-btn', onClick: onClose }, '关闭')),
          h('div', { className: 'ct-modal-body' },
            tab('游戏', h('div', null,
              field('游戏根目录', 'gameDir', 'D:\\Games\\AzurPromiliaJP'),
              field('启动器目录（可选）', 'launcherDir', ''),
              h('div', { className: 'ct-hint' }, '游戏包位置会根据根目录自动查找'))),
            tab('缓存', h('div', null,
              field('缓存目录', 'cacheDir', '从包体提取的骨架/粒子缓存写这里'),
              h('div', { className: 'ct-hint' }, '留空就用插件自己的缓存目录'))),
            tab('密钥', h('div', null,
              h('div', { className: 'ct-field' },
                h('span', null, 'UnityCN 密钥'),
                h('input', {
                  className: 'ct-input',
                  type: 'password',
                  value: keyDraft,
                  placeholder: cfg && cfg.unityCnKeySet
                    ? `已配置（尾 ${cfg.unityCnKeyTail || '****'}），留空表示不改`
                    : '32 位十六进制',
                  onChange: (e) => setKeyDraft(e.target.value),
                })),
              h('div', { className: 'ct-bar' },
                h('span', { className: 'ct-hint' },
                  (cfg && cfg.unityCnKeySet)
                    ? '已配置，包体能解开'
                    : '未配置：日服包体解不开，扫描会失败'),
                h('button', {
                  className: 'ct-btn',
                  disabled: busy || !(cfg && cfg.unityCnKeySet),
                  onClick: async () => {
                    setBusy(true)
                    try {
                      const res = await call({ action: 'configSet', patch: { clearUnityCnKey: true } })
                      if (res.ok) { setCfg(res.config); setKeyDraft(''); setNote('密钥已清空') }
                      else setNote(`清空失败：${res.error}`)
                    } finally { setBusy(false) }
                  },
                }, '清空密钥')))),
            tab('索引', h('div', null,
              h('div', { className: 'ct-hint', style: { lineHeight: 1.7 } },
                '角色表和预制体索引来自游戏包体，换机器或清过数据之后要跑一次；'
                + '平时只在游戏更新后做增量。'),
              h('div', { className: 'ct-bar', style: { marginTop: 10 } },
                h('button', {
                  className: 'ct-btn',
                  disabled: !!(initSnap && initSnap.running),
                  onClick: () => window.dispatchEvent(new CustomEvent('cloth-studio:init', { detail: { full: false } })),
                }, initSnap && initSnap.running
                  ? '正在跑…'
                  : (initSnap && initSnap.ready ? '重新初始化' : '开始初始化')),
                h('button', {
                  className: 'ct-btn',
                  disabled: !!(initSnap && initSnap.running),
                  onClick: () => window.dispatchEvent(new CustomEvent('cloth-studio:init', { detail: { full: true } })),
                  title: '100% 扫全部包，约 20 分钟；预筛漏包、找不到角色时用',
                }, '完整扫描')),
              initSnap && initSnap.running
                ? h('div', { className: 'ct-hint', style: { marginTop: 8, color: 'var(--ct-accent, #4a9eff)' } },
                  `正在扫描 · ${initSnap.stage || '准备中'}`
                  + (initSnap.total ? ` ${initSnap.done}/${initSnap.total}` : '')
                  + '（跑完会自动刷新角色表，可以关掉设置页）')
                : h('div', { className: 'ct-hint', style: { marginTop: 8 } },
                  initSnap && initSnap.ready
                    ? `已就绪 · ${((initSnap.artifacts || {}).chars) || 0} 个角色；游戏更新后点「重新初始化」做增量`
                    : '还没初始化：点「开始初始化」，首次大概 2 分钟'),
              initSnap && initSnap.error
                ? h('div', { className: 'ct-hint', style: { marginTop: 6, color: '#ff6b6b' } },
                  `上次扫描出错：${initSnap.error}`)
                : null)),
            tab('高级', h('div', null,
              field('python 解释器', 'python', '留空用内置运行时；改了要重启插件'),
              field('额外包目录 PYTHONPATH', 'pythonPath', 'UnityPy/lz4 等第三方包的目录，分号分隔'),
              field('GLB 导出目录（可选/兼容旧预览）', 'glbDir', ''),
              h('div', { className: 'ct-h3', style: { marginTop: 14 } }, '包预筛（决定首跑扫多少包）'),
              field('节点数门槛', 'scanNodes', '出厂 50：结构里的节点数达到这个数就当成候选包'),
              field('最大节点字节门槛', 'scanNodeMax', '出厂 500000：最大那个节点超过这个字节数也算候选'),
              h('div', { className: 'ct-field' },
                h('span', null, '包索引补全方式'),
                h('select', {
                  className: 'ct-select',
                  value: form.indexFill || 'slow',
                  onChange: (e) => setForm((cur) => ({ ...cur, indexFill: e.target.value })),
                },
                h('option', { value: 'slow' }, '一点点补（每次启动最多 15 秒）'),
                h('option', { value: 'full' }, '一次跑完（首次可能几十分钟）'))),
              h('div', { className: 'ct-hint', style: { marginTop: 6, lineHeight: 1.6 } },
                '包索引是本地缓存（记录每个包的段表，不碰游戏文件）。'
                + '索引没补全时，重启插件后第一次操作要多花十几秒重新比对；'
                + '选「一次跑完」就是把这个坑一次性填平——首次打开会慢，之后启动就快。'),
              h('div', { className: 'ct-hint', style: { marginTop: 6, lineHeight: 1.6 } },
                '两个门槛是「或」：满足任一条就进候选。预筛只读包头部（不读数据、不解密），'
                + '所以很快；真正花时间的是把候选包整包解开确认，扫多少包由它决定。'
                + '参考（样本：110 个含布料的包 + 1500 个普通包）：',
                h('br'),
                '· 50 / 500KB：命中 94%、要扫 25% 的包 → 首跑约 15 分钟；漏掉的 7 个都不被现有角色引用',
                h('br'),
                '· 20 / 200KB：命中 99%、要扫 44% → 首跑约 24 分钟（最全，也最慢）',
                h('br'),
                '· 再往上收紧（如 60 / 500KB）：会漏掉一个装角色组件的包，8 个角色会「找不到组件」',
                h('br'),
                '调完之后要重新扫一次才生效：索引按包大小和修改时间记指纹，只会重扫变动过的包。'))),
            checks ? h('div', { className: 'ct-checks' }, checks.map((c) => h('div', {
              key: c.name,
              className: 'ct-check',
              'data-ok': c.ok ? '1' : '0',
            }, h('b', null, c.ok ? '✓' : '✗'), h('span', null, c.name),
               h('span', { className: 'ct-hint' }, c.detail || '')))) : null,
            note ? h('div', { className: 'ct-hint', style: { marginTop: 10 } }, note) : null,
            h('div', { className: 'ct-bar', style: { marginTop: 12 } },
              h('button', { className: 'ct-btn ct-btn-primary', disabled: busy, onClick: save }, busy ? '处理中…' : '保存'),
              h('button', { className: 'ct-btn', disabled: busy, onClick: test }, '测试连接'),
              h('span', { className: 'ct-hint' }, '保存后路径/密钥立即生效')),
          )))
    }

    function WindowLayer() {
      const open = useWindowOpen()
      const [settingsOpen, setSettingsOpen] = useState(false)
      useEffect(() => {
        if (!open) return undefined
        const onKey = (e) => {
          if (e.key !== 'Escape') return
          if (settingsOpen) setSettingsOpen(false)
          else setWindowOpen(false)
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
      }, [open])
      if (!open) return null
      return h('div', {
        className: 'ct-modal-backdrop',
        onClick: (e) => { if (e.target === e.currentTarget) setWindowOpen(false) },
      },
        h('div', { className: 'ct-modal', role: 'dialog', 'aria-label': '布料参数' },
          h('div', { className: 'ct-modal-head' },
            h('div', { className: 'ct-modal-title' }, '布料工作台'),
            h('span', { className: 'ct-hint' }, 'Esc 或点空白处关闭 · 宽度按屏幕自适应'),
            h('button', { className: 'ct-btn', onClick: () => setSettingsOpen(true) }, '⚙ 设置'),
            h('button', { className: 'ct-btn', onClick: () => setWindowOpen(false) }, '关闭')),
          h('div', { className: 'ct-modal-body' },
            h(ErrorBoundary, { where: 'window' }, h(Section))),
          h(ErrorBoundary, { where: 'settings' }, h(SettingsModal, {
            open: settingsOpen, onClose: () => setSettingsOpen(false),
          }))))
    }

    // 诊断：把三层日志的最后一段拉出来，出问题时直接复制给开发
    function formatDiag(d) {
      if (!d || d.ok === false) return `诊断失败：${(d && d.error) || '未知'}`
      const w = d.worker || {}
      const head = [
        `trace   ${d.trace}`,
        `when    ${d.when}`,
        `worker  pid=${w.pid} restarts=${w.restarts} waiting=${w.waiting} lastExit=${JSON.stringify(w.lastExit)}`,
        `files   ${JSON.stringify(d.files)}`,
      ].join('\n')
      const join = (name, lines) => `\n--- ${name}（最后 ${(lines || []).length} 条）---\n${(lines || []).join('\n')}`
      return `${head}${join('host.log', d.host)}${join('client.log', d.client)}`
    }

    function DiagBox() {
      const [text, setText] = useState('')
      const [busy, setBusy] = useState(false)
      const [note, setNote] = useState('')

      const load = useCallback(async () => {
        setBusy(true)
        setNote('')
        try {
          const res = await call({ action: 'diag', lines: 150 })
          setText(formatDiag(res))
          setNote(res && res.ok ? '已取到，复制下面全文即可' : `取日志失败：${(res && res.error) || '未知'}`)
        } catch (error) {
          setNote(`取日志出错：${error.message}`)
        } finally {
          setBusy(false)
        }
      }, [])

      return h('details', {
        className: 'ct-diag',
        onToggle: (e) => { if (e.target.open && !text && !busy) load() },
      },
        h('summary', null, '诊断日志（出问题先看这里）'),
        h('div', { className: 'ct-fields', style: { marginTop: 8 } },
          h('button', { className: 'ct-btn', onClick: load, disabled: busy }, busy ? '读取中…' : '刷新'),
          h('button', {
            className: 'ct-btn',
            onClick: async () => {
              const ok = await copyText(text)
              setNote(ok ? '已复制到剪贴板' : '复制失败，请手动选中')
            },
            disabled: !text,
          }, '复制全文'),
          note ? h('span', { className: 'ct-hint' }, note) : null),
        text ? h('pre', { className: 'ct-diag-pre' }, text) : h('div', { className: 'ct-hint' }, '展开后自动读取'))
    }

    // ================================================================
    // 预览：骨骼 + 布料粒子，点阵画法
    // 数据来自后端 `bone` 动作（首次会从包体重建并缓存），这里只做显示和
    // 一个近似的弹簧-阻尼求解。数值不等于游戏里的 MagicaCloth2，
    // 但"改哪一项往哪边动、阻尼够不够、回不回位"这些趋势是一致的。
    // ================================================================
    const PIECE_COLORS = ['#7dd3fc', '#fca5a5', '#fcd34d', '#a7f3d0', '#c4b5fd',
      '#fdba74', '#f9a8d4', '#bef264', '#67e8f9', '#e879f9', '#93c5fd', '#fde68a']
    // 预览「柔软度」：只影响 2D 预览的求解器，不会写进包。
    // 用户可以直接拖滑条找手感，数值告诉我就能定默认值。
    let PREVIEW_SOFT = 1
    // 预览风开关：默认关。静止时布料必须一动不动（用户：点无法完全处于静止）。
    // 组件里的 windMoving 有值时按它走，否则只有手动打开风才吹。
    let PREVIEW_WIND = 0
    const PREVIEW_CAP = 400          // 超过这个粒子数就只模拟前 N 个，并把其余画灰
    const MOTIONS = [
      ['still', '静止'], ['idle', '待机'], ['sway', '甩一下'],
      ['turn', '转身'], ['walk', '走'], ['jump', '跳'],
    ]
    const AB_MODES = [['cur', '我的值'], ['orig', '原版'], ['compare', '对比']]
    // 角色朝 +Z（刘海在这边、后发在 -Z），所以 yaw=0 看到的就是正脸
    const VIEWS = [['front', '正面', 0], ['side', '侧面', Math.PI / 2], ['iso', '斜 45°', Math.PI / 4]]

    // 每块布料内部按"最近 3 个邻居"连距离约束 + "隔一个邻居"连弯曲约束，
    // 结构尽量贴近 MagicaCloth2 的约束集合，但只取近似。
    function makeLinks(rest) {
      const n = rest.length
      const edges = []
      const seen = new Set()
      for (let i = 0; i < n; i++) {
        const near = []
        for (let j = 0; j < n; j++) {
          if (j === i) continue
          const dx = rest[j][0] - rest[i][0]
          const dy = rest[j][1] - rest[i][1]
          const dz = rest[j][2] - rest[i][2]
          near.push([dx * dx + dy * dy + dz * dz, j])
        }
        near.sort((a, b) => a[0] - b[0])
        for (let k = 0; k < Math.min(3, near.length); k++) {
          const j = near[k][1]
          const key = i < j ? `${i}-${j}` : `${j}-${i}`
          if (seen.has(key)) continue
          seen.add(key)
          edges.push([i, j, Math.sqrt(near[k][0])])
        }
      }
      // 弯曲：i 和"隔一个"的邻居，长度取静止时长度
      const bends = []
      const bseen = new Set()
      for (const [i, j] of edges) {
        // 找一个同时连着 i 和 j 的第三个点
        for (const [a, b] of edges) {
          if (a !== i && b !== i) continue
          const other = a === i ? b : a
          if (other === j) continue
          if (!(edges.some(([p, q]) => (p === other && q === j) || (p === j && q === other)))) continue
          const key = other < j ? `${other}-${j}` : `${j}-${other}`
          if (bseen.has(key)) continue
          bseen.add(key)
          bends.push([other, j, Math.hypot(
            rest[j][0] - rest[other][0], rest[j][1] - rest[other][1], rest[j][2] - rest[other][2])])
          break
        }
      }
      return { edges, bends }
    }

    function bodyState(mode, t, amp) {
      let a = 0
      let by = 0
      let bx = 0
      if (mode === 'idle') {
        // 待机不是"死机"：站着也有呼吸和重心微晃，布料一直在被轻轻带动
        a += Math.sin(t * 0.85) * 0.08 * amp
        bx = Math.sin(t * 0.85) * 0.012 * amp
      } else if (mode === 'turn') {
        a += Math.sin(t * 2.6) * 0.9 * amp
        bx = Math.sin(t * 2.6) * 0.03 * amp
      } else if (mode === 'walk') {
        a += Math.sin(t * 1.1) * 0.22 * amp
        // 步子用平滑的 1-cos，不用 |sin|：绝对值在脚下那一下有折角，
        // 相当于每步都"跺"一下，布会被反复颠起来
        by = (1 - Math.cos(t * 2.2 * Math.PI)) / 2 * 0.045 * amp
        bx = Math.sin(t * 1.1) * 0.04 * amp
      } else if (mode === 'sway') {
        // 甩一下 = 一次快速转身再回来（0.45 秒的半个正弦），之后身体就不动了。
        // 身体停下之后布料还在自己晃，这段"身体不动、布在动"才是布料参数的味道。
        const T = 0.45
        if (t < T) {
          // 同样不用 sin：sin 在半程结束时速度最大（-3.5rad/s），身体突然停住
          // 等于猛刹一下，布会弹。用 (1-cos)/2 两端速度都是 0。
          const k = t / T
          const env = (1 - Math.cos(2 * Math.PI * k)) / 2
          a += env * 0.5 * amp
          by += env * 0.02 * amp
          // 甩身时上身会整体侧移（骨盆带动的），胸口那些靠近中线的点
          // 光靠"原地扭转"几乎不动，加上侧移才像人甩了一下
          bx += env * 0.055 * amp
        }
      } else if (mode === 'jump') {
        // 点一下跳一下：0.9 秒完成起跳落地。
        // 用 (1-cos)/2 而不是 sin：sin 在落地那一刻速度还有 -1.1m/s，然后突然归零，
        // 等于给全身一个"急刹车"的冲击，布被这一下弹起来两三下就不像布了。
        // (1-cos)/2 起跳和落地两端速度都是 0，是真正的"跳一下"。
        const T = 0.9
        const tLand = 0.75
        const tAbs = T - tLand
        const h = 0.32 * amp
        // t 是"点了跳之后过了多久"，会一直涨下去：
        // 必须整体夹在 [0, T) 里，否则落地之后 k>1，(k-k²) 变负 → by 一路涨到天上
        if (t >= 0 && t < T) {
          if (t < tLand) {
            // 起跳/落地两端速度为 0：不然第一帧速度从 0 直接跳到 1.6m/s，
            // 等于给所有布料一记无限大的加速度，胸口会被弹飞（实测 9cm）。
            const k = t / tLand
            by = h * (1 - Math.cos(2 * Math.PI * k)) / 2
          } else {
            // 落地"顿"一下：0.12 秒里压 3cm 再回位，这一下的速度突变就是回弹来源
            const k = (t - tLand) / tAbs
            by = -0.025 * amp * 4 * (k - k * k)
          }
        }
      }
      return { a, by, bx: bx || 0 }
    }

    function anchorPos(bone, off, body) {
      const ca = Math.cos(body.a)
      const sa = Math.sin(body.a)
      const bx = bone[0] * ca + bone[2] * sa
      const bz = -bone[0] * sa + bone[2] * ca
      const tx = body.bx || 0
      const tz = body.bz || 0
      return [bx + off[0] * ca + off[2] * sa + tx,
        bone[1] + off[1] + body.by,
        bz - off[0] * sa + off[2] * ca + tz]
    }

    // 一步 XPBD-lite：预测 → 约束投影 → 速度回写
    // ================================================================
    // 布料求解器（2026-12-08 重写）
    // 旧版是"位置投影为主 + 一堆魔法系数"，结果面板上大半参数拖了看不到变化：
    // 位置被弹簧/上限投影直接拉回静止姿态，参数只影响投影之外的零头。
    // 这里改成力模型：
    //   力 = 重力 + 风 + 身体惯性 + 弹簧(springPower/tether/blendWeight) + 角度回正
    //   阻尼 = damping/attenuation（每帧指数衰减）
    //   约束 = 距离(distance) / 弯曲(bend) / 上限(springLimit) / 角度限制 / 碰撞
    // 每个参数都能在"力"或"约束刚度"里找到对应的项，不存在只在注释里出现的参数。
    // ================================================================
    function stepPiece(p, st, pr, body, dt) {
      const n = st.x.length
      if (!n) return
      const h = Math.min(0.05, Math.max(0.002, dt))
      const x = st.x
      const xp = st.xp
      const v = st.v
      const c01 = (val) => Math.min(1, Math.max(0, Number.isFinite(Number(val)) ? Number(val) : 0))
      const numOf = (val, d) => (Number.isFinite(Number(val)) ? Number(val) : d)
      const on = (val, d) => (val === undefined ? d : (val ? 1 : 0))
      const isBonePiece = !!(p.softPin && p.softPin.some(Boolean))
      const sp = Number(p.spacing) > 1e-4 ? Number(p.spacing) : 0.05
      // 预览柔软度倍率（UI 上的滑条；不在 client.js 里时按 1）
      const softK = (typeof PREVIEW_SOFT === 'number' && PREVIEW_SOFT > 0) ? PREVIEW_SOFT : 1
      // 柔软度只作用于"布 / 头发"。骨骼弹簧（胸部）是长在骨头上的肉，
      // 跟着柔软度一起变软就会在跳跃时甩出去（实测 7~13cm）——骨头件一律按 1。
      const softKb = (p.softPin && p.softPin.some(Boolean)) ? 1 : softK
      // 骨骼弹簧的点是一串骨链（胸：InnerBreast → InnerBreast1 → ClothBreastA01/02/03）。
      // 根骨长在身体上，几乎不动；越往末梢越自由。以前所有点一样软，
      // 结果前端（末梢）和后端（根骨）的动作分不清，看起来"前后翻了"。
      const boneW = (() => {
        if (!p.spring2 || !p.anchor || !p.boneParent) return null
        const par = p.boneParent
        const depthOf = (bi) => {
          let d = 0
          let cur = bi
          while (cur >= 0 && cur < par.length && par[cur] >= 0 && d < 32) { cur = par[cur]; d++ }
          return d
        }
        const ds = p.anchor.map((bi) => (bi >= 0 ? depthOf(bi) : 0))
        const minD = Math.min(...ds)
        const span = Math.max(...ds) - minD
        return ds.map((d) => (span > 0 ? (d - minD) / span : 0.5))
      })()

      // ---------------- 参数 ----------------
      const gravity = numOf(pr.gravity, 0)
      const gDirRaw = [numOf(pr.gravityDirX, 0), numOf(pr.gravityDirY, -1), numOf(pr.gravityDirZ, 0)]
      const gLen = Math.hypot(gDirRaw[0], gDirRaw[1], gDirRaw[2]) || 1
      const gDir = [gDirRaw[0] / gLen, gDirRaw[1] / gLen, gDirRaw[2] / gLen]
      const gravityFalloff = c01(pr.gravityFalloff ?? 0) * 0.85
      const angleGravFall = c01(pr.angleGravityFalloff ?? 0) * 0.6
      const angFalloff = 1 - gravityFalloff * 0.5 - angleGravFall * 0.5

      const bw = c01(pr.blendWeight ?? 1)
      const springUse = on(pr.springUse, 1)
      const springPower = Math.max(0, numOf(pr.springPower, 0.02))
      const springLimit = Math.max(0, numOf(pr.springLimit, 0.3))
      const distK = c01(pr.distance ?? 0.5)
      const bendK = c01(pr.bend ?? 0.2)
      const tether = c01(pr.tether ?? 0.3)
      const damping = c01(pr.damping ?? 0.1)
      const atten = c01(pr.attenuation ?? 0)
      const angleRestore = c01(pr.angleRestore ?? 0.4) * on(pr.useAngleRestore, 1)
      const poseW = c01(pr.pose ?? 0)
      const smoothing = c01(pr.smoothing ?? 0.4)
      const friction = c01(pr.friction ?? 0.2)
      const clothMass = c01(pr.clothMass ?? 0)
      const invMass = 1 / (0.5 + clothMass)
      const inertiaW = c01(pr.inertiaWorld ?? 1)
      const inertiaL = c01(pr.inertiaLocal ?? 1)
      const moveLimit = Math.max(0, numOf(pr.moveLimit, 5))
      const partLimit = Math.max(0, numOf(pr.particleLimit, 4))
      const vmax = Math.max(0.2, Math.min(moveLimit > 0 ? moveLimit : 99, partLimit > 0 ? partLimit : 99))
      const rotLimitRad = Math.max(0.01, numOf(pr.rotLimit, 360)) * Math.PI / 180
      const rotInterp = c01(pr.rotInterpolate ?? 0.5)
      const rootRotK = c01(pr.rootRotation ?? 0.5)
      const smoothK = 1 - 0.85 * smoothing
      const stabilizeT = Math.max(0, numOf(pr.stabilizeTime, 0.5))
      const teleportD = Math.max(0.1, numOf(pr.teleportDist, 0.5))
      st.age = (st.age || 0) + h
      st.t = (st.t || 0) + h
      const stabilize = stabilizeT > 0 && st.age < stabilizeT ? 1 - st.age / stabilizeT : 0

      // 风：influence 只是倍率，实际风速来自 movingWind（默认 0），
      // 但组件 influence 本身就代表"环境风对该布的作用率"，所以没有 movingWind 时
      // 也给一股很轻的基准风，否则 wind 面板永远是死的（用户实测）。
      // influence 的范围是 0~2，不能用 c01 夹到 1（否则 1 和 2 完全一样）
      const windAmp = Math.min(2, Math.max(0, numOf(pr.wind, 0)))
      const windFreq = Math.max(0, numOf(pr.windFrequency, 1))
      const windTurb = Math.min(2, Math.max(0, numOf(pr.windTurbulence, 0.5)))
      const windBlend = c01(pr.windBlend ?? 0.5)
      const windSync = c01(pr.windSync ?? 0)
      const windDepth = c01(pr.windDepth ?? 0)
      const windMoving = Math.max(0, numOf(pr.windMoving, 0))
      const windSpeed = windMoving > 0
        ? windMoving
        : ((typeof PREVIEW_WIND === 'number' ? PREVIEW_WIND : 0) ? 1.0 : 0)
      const tipMul = (onCurve, tip, dflt) => (onCurve ? Math.max(0.05, numOf(tip, dflt)) : 1)
      const kAngleCurve = tipMul(on(pr.angleCurve, 1), pr.angleCurveTip, 1)
      const kDistCurve = tipMul(on(pr.distCurve, 0), pr.distCurveTip, 1)
      const kDampCurve = tipMul(on(pr.dampCurve, 0), pr.dampCurveTip, 1)
      const kRadiusCurve = tipMul(on(pr.radiusCurve, 0), pr.radiusCurveTip, 1)

      // ---------------- 转身：让"身体坐标系"滞后一点 ----------------
      // 以前是每帧把整块布跟着身体硬转（x 和 xp 一起转），布和身体完全同步，
      // 看起来就是一块钢板（用户："改完梆梆硬"）。转动本来就该由骨头带动固定点、
      // 自由点靠弹簧/约束去跟 —— 这里只让参考坐标系平滑跟随，布才会被甩起来。
      const prevBody = st.body
      st.body = { a: body.a, by: body.by, bx: body.bx || 0, bz: body.bz || 0 }
      if (st.restA === undefined) st.restA = body.a
      {
        const daRaw = (body.a - st.restA) * smoothK * (0.55 + 0.9 * rotInterp)
        const da = Math.max(-rotLimitRad, Math.min(rotLimitRad, daRaw))
        st.restA += da
      }
      const bodyR = { a: st.restA, by: body.by, bx: body.bx || 0, bz: body.bz || 0 }
      body = bodyR

      // ---------------- 静止姿态（身体坐标系里的 rest） ----------------
      const ca = Math.cos(body.a)
      const sa = Math.sin(body.a)
      if (!st.restN || st.restN.length !== n) st.restN = p.rest.slice(0, n).map((q) => q.slice())
      const restN = st.restN
      // 注意：静止姿态里**不能**加任何随时间抖动的项。
      // 0.1.41 曾把 springNormal 当噪声乘进 restN（默认 1.0），结果整块布
      // 每帧被目标位置推来推去 —— 除了钉在骨头上的胸点，全身都在抽搐（用户实测）。
      // springNormal 在引擎里是"法线方向的弹簧比例"，只影响刚度。
      const noiseA = c01(pr.springNoise ?? 0) * sp * 0.02
      for (let i = 0; i < n; i++) {
        const r = p.rest[i]
        restN[i][0] = r[0] * ca + r[2] * sa + (body.bx || 0)
        restN[i][1] = r[1] + body.by
        restN[i][2] = -r[0] * sa + r[2] * ca + (body.bz || 0)
      }
      // 瞬移：身体一下挪太远，直接贴回静止姿态，避免拉丝
      if (prevBody) {
        const jumped = Math.hypot((body.bx || 0) - (prevBody.bx || 0), body.by - prevBody.by,
          (body.bz || 0) - (prevBody.bz || 0))
        if (jumped > teleportD) {
          for (let i = 0; i < n; i++) {
            for (let k = 0; k < 3; k++) { x[i][k] = restN[i][k]; xp[i][k] = restN[i][k]; v[i][k] = 0 }
          }
        }
      }

      // 骨骼弹簧整块都当"挂在骨链上的肉"处理：即使数据里有几个点标成自由的
      // （invMass=1，比如 1_05_107002 的胸 4 点里 2 点），也走同一个振子，
      // 否则那几点会被约束甩出 9cm。
      const pinned = isBonePiece ? p.rest.map(() => true) : (p.pinned || [])
      const soft = isBonePiece ? p.rest.map(() => true) : (p.softPin || [])
      const boneAt = (i) => anchorPos(p.bones[p.anchor[i]], p.off[i] || [0, 0, 0], body)
      const anchorOf = (i) => {
        const bi = p.anchor ? p.anchor[i] : -1
        return (bi !== undefined && bi !== null && bi >= 0) ? anchorPos(p.bones[bi], [0, 0, 0], body) : restN[i]
      }

      // ---------------- 固定点 ----------------
      for (let i = 0; i < n; i++) {
        if (!pinned[i]) continue
        const A = boneAt(i)
        xp[i][0] = x[i][0]; xp[i][1] = x[i][1]; xp[i][2] = x[i][2]
        if (soft[i]) {
          // 骨骼弹簧（胸部）：在"跟着骨头走的坐标系"里解欠阻尼振子。
          // 追着运动目标跑的老写法永远落后 v/ω（想追紧要 ω≈350，60Hz 积不出来），
          // 所以怎么调都"硬、不回弹"。这里减掉骨头自身速度，只让"骨头加速"产生滞后：
          // u_eq = -a/ω²，ζ≈0.35，落地会弹两下再停。
          const vv = v[i]
          if (!st.gA) st.gA = []
          const prevA = st.gA[i] || A
          const vAx = (A[0] - prevA[0]) / h
          const vAy = (A[1] - prevA[1]) / h
          const vAz = (A[2] - prevA[2]) / h
          st.gA[i] = [A[0], A[1], A[2]]
          // 全部用参数区的数：
          //   springPower → 刚度（出厂 0.04 ≈ 2.5Hz 的肉感）
          //   damping + attenuation → 阻尼比
          //   springLimit → 最大偏移
          //   骨链权重只做 35% 的轻调（末梢稍软），不再自己造 1200/300 这种数
          const bw2 = boneW ? boneW[i] : 0.5
          const w2 = 40000 * springPower * springUse / (0.5 + clothMass) * (1 - 0.55 * bw2)
          // MagicaCloth2 里 damping=0.3 是**正常值**，不是接近临界阻尼；
          // 之前按 0.9 倍放大，出厂 0.3 直接算出 ζ≈0.48 → 弹一下就没有了。
          const zeta = Math.min(1.2, Math.max(0.08, 0.10 + damping * 0.5 + atten * 0.12))
          const dampC = 2 * zeta * Math.sqrt(Math.max(1, w2))
          const sagMag = gravity * 0.0008 * (1 - gravityFalloff)
          // 拆成 3 个子步：60Hz 下 ω²=6000 显式积分会发散，子步把 ωh 压到 0.3
          const sub = 3
          const hh = h / sub
          for (let k = 0; k < sub; k++) {
            let rx = vv[0] - vAx
            let ry = vv[1] - vAy
            let rz = vv[2] - vAz
            const ux = x[i][0] - A[0] - gDir[0] * sagMag
            const uy = x[i][1] - A[1] - gDir[1] * sagMag
            const uz = x[i][2] - A[2] - gDir[2] * sagMag
            rx += (-w2 * ux - dampC * rx) * hh
            ry += (-w2 * uy - dampC * ry) * hh
            rz += (-w2 * uz - dampC * rz) * hh
            if (windAmp > 0) {
              const ph = st.t * windFreq * 6.283 + i * 1.7 + k * 0.1
              const gust = windAmp * windSpeed * 2.2 * (0.6 + 0.4 * Math.sin(ph)) * (0.4 + 0.6 * windBlend)
              rx += gust * hh
              rz += gust * Math.sin(ph * 0.6) * hh * windSync
            }
            x[i][0] = A[0] + gDir[0] * sagMag + ux + rx * hh
            x[i][1] = A[1] + gDir[1] * sagMag + uy + ry * hh
            x[i][2] = A[2] + gDir[2] * sagMag + uz + rz * hh
            vv[0] = vAx + rx
            vv[1] = vAy + ry
            vv[2] = vAz + rz
          }
          // 最大偏移 = 参数区的 springLimit（出厂 0.1 = 10cm）
          const cap = Math.max(0.02, springLimit)
          const dx = x[i][0] - A[0]
          const dy = x[i][1] - A[1]
          const dz = x[i][2] - A[2]
          const d = Math.hypot(dx, dy, dz)
          if (d > cap) {
            const f = cap / d
            x[i][0] = A[0] + dx * f
            x[i][1] = A[1] + dy * f
            x[i][2] = A[2] + dz * f
            vv[0] *= 0.3
            vv[1] *= 0.3
            vv[2] *= 0.3
          }
        } else {
          x[i][0] = A[0]; x[i][1] = A[1]; x[i][2] = A[2]
          v[i][0] = 0; v[i][1] = 0; v[i][2] = 0
        }
      }

      // ---------------- 自由点：力积分 ----------------
      // 「软硬」= tether/spring 的刚度。0.1.44 之前 tether 系数是 2200，
      // 布被死死钉在静止姿态上，跳一下只来得及"弹一下"（用户：像很硬的弹簧）。
      // 现在：tether 450、spring 1200，阻尼按 ζ≈0.8 配 —— 跳一次滞后 8~10cm，
      // 落地后 2cm 内收住，静止自然垂 1~2cm。
      const dampCoeff = Math.exp(
        -Math.min(20, (damping * 85 * kDampCurve + atten * 24) / Math.max(0.15, softKb)) * h,
      )
      const kSpring = springUse * springPower * 1200 * (0.25 + 0.75 * bw) * invMass
        / Math.max(0.15, softKb)
        * (0.5 + 0.5 * c01(pr.springNormal ?? 1))
      const kSpringXZ = kSpring * 0.25
      // 骨骼弹簧（胸部）是长在骨头上的肉，比自由布料更贴骨头：
      // 刚度 2.5 倍，静止下垂从 1.3cm 收到 0.5cm，滞后和晃动都还在。
      // 骨骼弹簧（胸部）是长在骨头上的肉：比自由布料贴得紧得多，
      // 而且**不吃柔软度**——柔软度是给布/头发用的，胸部跟着一起变软就飞了。
      const kTether = tether * 450 * invMass / Math.max(0.2, softKb)
      const kAngle = angleRestore * 260 * kAngleCurve * invMass
      const kPose = poseW * 40 * invMass
      const bodyVx = prevBody ? ((body.bx || 0) - (prevBody.bx || 0)) / h : 0
      const bodyVy = prevBody ? (body.by - prevBody.by) / h : 0
      const bodyVz = prevBody ? ((body.bz || 0) - (prevBody.bz || 0)) / h : 0
      const bodyAx = prevBody && st.bv ? (bodyVx - st.bv[0]) / h : 0
      const bodyAy = prevBody && st.bv ? (bodyVy - st.bv[1]) / h : 0
      const bodyAz = prevBody && st.bv ? (bodyVz - st.bv[2]) / h : 0
      st.bv = [bodyVx, bodyVy, bodyVz]
      const kIner = (inertiaW * 0.6 + inertiaL * 0.4) * invMass * 2.2
      // 速度拖拽：布跟着身体走靠的是"速度差"，不是位置弹簧
      const kDrag = (0.6 + 2.0 * friction) * (0.4 + 0.6 * c01(pr.inertiaWorld ?? 1)) * invMass
        / Math.max(0.3, softKb)
      for (let i = 0; i < n; i++) {
        if (pinned[i]) continue
        const p0 = x[i]
        const q = xp[i]
        const vv = v[i]
        q[0] = p0[0]; q[1] = p0[1]; q[2] = p0[2]
        // springNoise：很小的高频扰动（默认 0，只有用户明确开才有一点"布感"）
        if (noiseA > 0) {
          const ph = st.t * 21 + i * 2.1
          vv[0] += Math.sin(ph) * noiseA * 2
          vv[2] += Math.sin(ph * 0.7 + 1.3) * noiseA * 2
        }
        // 重力
        let ax = gDir[0] * gravity * angFalloff
        let ay = gDir[1] * gravity * angFalloff
        let az = gDir[2] * gravity * angFalloff
        // 弹簧（拉回静止姿态）。水平方向只给 1/4 刚度：
        // 竖直方向要撑住重力下垂（太小会挂成一坨），水平方向要能晃（和竖直一样硬
        // 就是一块钢板，用户："改完梆梆硬"）。
        const r0 = restN[i]
        ax += (r0[0] - p0[0]) * kSpringXZ
        ay += (r0[1] - p0[1]) * kSpring
        az += (r0[2] - p0[2]) * kSpringXZ
        // tether：更强的"回到原位"（引擎里 tether 是距离约束的替代）
        if (kTether > 0) {
          ax += (r0[0] - p0[0]) * kTether
          ay += (r0[1] - p0[1]) * kTether
          az += (r0[2] - p0[2]) * kTether
        }
        // 角度回正：只转方向，不改长度
        if (kAngle > 0) {
          const A = anchorOf(i)
          const dxr = r0[0] - A[0]
          const dyr = r0[1] - A[1]
          const dzr = r0[2] - A[2]
          const len = Math.hypot(dxr, dyr, dzr)
          if (len > 1e-5) {
            const dcx = p0[0] - A[0]
            const dcy = p0[1] - A[1]
            const dcz = p0[2] - A[2]
            const dl = Math.hypot(dcx, dcy, dcz) || 1e-5
            ax += (A[0] + dxr / len * dl - p0[0]) * kAngle
            ay += (A[1] + dyr / len * dl - p0[1]) * kAngle
            az += (A[2] + dzr / len * dl - p0[2]) * kAngle
          }
        }
        // pose：跟随动画姿态（把偏移压回去）
        if (kPose > 0) {
          ax += (r0[0] - p0[0]) * kPose
          ay += (r0[1] - p0[1]) * kPose
          az += (r0[2] - p0[2]) * kPose
        }
        // 身体惯性（世界平移）：只有加速度那一瞬间有反冲
        ax -= bodyAx * kIner
        ay -= bodyAy * kIner
        az -= bodyAz * kIner
        // 空气/摩擦拖拽：布和身体速度之间的差被拉着走。
        // 这是布跟着人走的原因（不是位置弹簧），也是它松手后会顺着力道滑一段的原因。
        ax += (bodyVx - vv[0]) * kDrag
        ay += (bodyVy - vv[1]) * kDrag
        az += (bodyVz - vv[2]) * kDrag
        // 风
        if (windAmp > 0) {
          const ph = st.t * windFreq * 6.283 + i * 0.7
          const turb = Math.sin(ph * 2.7 + i * 1.9) * windTurb
          const depthK = 1 - windDepth * Math.min(1, (st.t % 7) / 7)
          const gust = windAmp * windSpeed * 6
            * (0.6 + 0.4 * Math.sin(ph) + turb * 0.5) * depthK * (0.4 + 0.6 * windBlend)
          ax += gust
          az += gust * Math.sin(ph * 0.6) * windSync
        }
        // 阻尼
        vv[0] = (vv[0] + ax * h) * dampCoeff
        vv[1] = (vv[1] + ay * h) * dampCoeff
        vv[2] = (vv[2] + az * h) * dampCoeff
        p0[0] += vv[0] * h
        p0[1] += vv[1] * h
        p0[2] += vv[2] * h
      }

      // ---------------- 约束（PBD） ----------------
      const edges = p.edges || []
      const bends = p.bends || []
      const ITER = 6
      const wOf = (i) => (pinned[i] ? 0 : 1)
      // 上限只当安全绳（4 个粒子间距），不负责软硬：
      // 上限压得比重力下垂还小，布就会constant贴在上限上，动起来像撞墙。
      // 位移上限：这是"撞墙"感的主要来源。
      // springLimit 在数据里常常只有 5cm（它本来是游戏里的安全带），
      // 但预览里如果按它夹，每一块布离骨头最多 5cm —— 动一下就被硬夹住，
      // 看起来就是"很硬的弹簧，只弹一下"。这里改成至少 3 个粒子间距，
      // springLimit 更大时才用它。
      // 骨骼弹簧（胸部）是"长在骨头上的肉"，离开自己骨尖的位移必须掐死：
      // 以前跳一下能甩出 7~13cm，看着像点飞了。给 3~5cm 的硬上限。
      const limD = isBonePiece
        ? Math.max(0.1, 3 * sp)
        : Math.max(
          springLimit > 0 ? springLimit : 0,
          3 * sp,
        )
      // 柔软度也放松结构约束：只调弹簧没用，形变多少其实是被约束卡住的。
      const softRig = Math.max(0.35, Math.sqrt(softKb))
      const dkEff = distK * kDistCurve / softRig
      for (let it = 0; it < ITER; it++) {
        if (dkEff > 0) {
          for (let e = 0; e < edges.length; e++) {
            const ia = edges[e][0]
            const ib = edges[e][1]
            const wa = wOf(ia)
            const wb = wOf(ib)
            const ws = wa + wb
            if (!ws) continue
            const a = x[ia]
            const b = x[ib]
            const dx = b[0] - a[0]
            const dy = b[1] - a[1]
            const dz = b[2] - a[2]
            const d = Math.hypot(dx, dy, dz) || 1e-6
            const f = (d - edges[e][2]) / d * dkEff * 0.95
            const ka = f * (wa / ws)
            const kb = f * (wb / ws)
            a[0] += dx * ka; a[1] += dy * ka; a[2] += dz * ka
            b[0] -= dx * kb; b[1] -= dy * kb; b[2] -= dz * kb
          }
        }
        if (bendK > 0) {
          for (let e = 0; e < bends.length; e++) {
            const ia = bends[e][0]
            const ib = bends[e][1]
            const wa = wOf(ia)
            const wb = wOf(ib)
            const ws = wa + wb
            if (!ws) continue
            const a = x[ia]
            const b = x[ib]
            const dx = b[0] - a[0]
            const dy = b[1] - a[1]
            const dz = b[2] - a[2]
            const d = Math.hypot(dx, dy, dz) || 1e-6
            const f = (d - bends[e][2]) / d * bendK * 0.06 / Math.max(0.35, softKb)
            const ka = f * (wa / ws)
            const kb = f * (wb / ws)
            a[0] += dx * ka; a[1] += dy * ka; a[2] += dz * ka
            b[0] -= dx * kb; b[1] -= dy * kb; b[2] -= dz * kb
          }
        }
        // 上限 + 角度限制
        for (let i = 0; i < n; i++) {
          if (pinned[i]) continue
          const p0 = x[i]
          const r0 = restN[i]
          let dx = p0[0] - r0[0]
          const dy = p0[1] - r0[1]
          let dz = p0[2] - r0[2]
          const d = Math.hypot(dx, dy, dz)
          if (d > limD) {
            const f = limD / d
            p0[0] = r0[0] + dx * f
            p0[1] = r0[1] + dy * f
            p0[2] = r0[2] + dz * f
          }
        }
      }

      // ---------------- 碰撞 / 背挡 / 最大距离 / 自碰撞 ----------------
      const collR = Math.max(0.002, numOf(pr.radius, 0.05)) * Math.max(0.05, kRadiusCurve)
      const collLimit = Math.max(0, numOf(pr.colliderLimitDist, 0.05))
      const colliderMode = numOf(pr.colliderMode, 1)
      const selfMode = numOf(pr.selfMode, 0)
      const selfThick = Math.max(0, numOf(pr.selfThickness, 0.01))
      const backstopOn = on(pr.backstop, 0)
      const backR = Math.min(0.5, Math.max(0, numOf(pr.backstopRadius, 0.2)))
      const backD = Math.min(0.5, Math.max(0, numOf(pr.backstopDist, 0.05)))
      const motionStiff = c01(pr.motionStiff ?? 0.5)
      const maxDistUse = on(pr.maxDistUse, 1)
      const maxDist = maxDistUse && Number(pr.maxDistance) > 0 ? Number(pr.maxDistance) : Infinity
      const angleLimOn = on(pr.angleLimitUse, 0)
      const angleLimRad = Math.max(0, numOf(pr.angleLimitAngle, 45)) * Math.PI / 180
      const angleLimK = c01(pr.angleLimitStiff ?? 0.5)

      const caps = []
      if (colliderMode > 0) {
        const seenB = new Set()
        const pts = []
        for (let i = 0; i < n && pts.length < 12; i++) {
          const bi = p.anchor ? p.anchor[i] : -1
          if (bi === undefined || bi === null || bi < 0 || seenB.has(bi)) continue
          seenB.add(bi)
          pts.push(anchorPos(p.bones[bi], [0, 0, 0], body))
        }
        pts.sort((a, b) => b[1] - a[1])
        if (pts.length === 1) caps.push([pts[0], pts[0]])
        for (let i = 0; i + 1 < pts.length; i++) caps.push([pts[i], pts[i + 1]])
      }
      const closestOnSeg = (p0, a, b) => {
        const abx = b[0] - a[0]
        const aby = b[1] - a[1]
        const abz = b[2] - a[2]
        const l2 = abx * abx + aby * aby + abz * abz
        if (l2 < 1e-12) return a
        let t = ((p0[0] - a[0]) * abx + (p0[1] - a[1]) * aby + (p0[2] - a[2]) * abz) / l2
        t = Math.max(0, Math.min(1, t))
        return [a[0] + abx * t, a[1] + aby * t, a[2] + abz * t]
      }
      // ---------------- 速度回写 + 限制 ----------------
      const ih = 1 / h
      for (let i = 0; i < n; i++) {
        if (pinned[i]) {
          if (!soft[i]) { v[i][0] = 0; v[i][1] = 0; v[i][2] = 0 }
          continue
        }
        const vv = v[i]
        // PBD 的收尾：速度必须由"实际位移"回写（v = (x - xPrev) / h）。
        // 只改位置不改速度会让约束和速度互相打架，静止时也会自己抖起来。
        if (Number.isFinite(x[i][0] - xp[i][0])) {
          vv[0] = (x[i][0] - xp[i][0]) * ih
          vv[1] = (x[i][1] - xp[i][1]) * ih
          vv[2] = (x[i][2] - xp[i][2]) * ih
        }
        if (!Number.isFinite(vv[0]) || !Number.isFinite(vv[1]) || !Number.isFinite(vv[2])) {
          vv[0] = 0; vv[1] = 0; vv[2] = 0
          x[i][0] = xp[i][0]; x[i][1] = xp[i][1]; x[i][2] = xp[i][2]
          continue
        }
        // 约束之后再衰减一次速度。PBD 每帧把重力/弹簧的位移投影回约束上，
        // 速度又被 (x-xp)/h 重新写出来，能量一直在注入 —— 只在受力阶段加阻尼
        // 压不住（实测 damping 0.05→0.8 一点变化都没有，静止时 1mm/帧的微动一直在）。
        // 骨骼弹簧（胸部）多减一点：它要"停得住"。
        {
          const keep = 1 - Math.min(0.6,
            (damping * 2 + atten) * h * (isBonePiece ? 4 : 1) / Math.max(0.4, softKb))
          vv[0] *= keep
          vv[1] *= keep
          vv[2] *= keep
        }
        // motionStiff：贴着身体的分量被吃掉一部分（越大越"粘"）
        if (motionStiff > 0) {
          vv[0] *= 1 - motionStiff * 0.15
          vv[2] *= 1 - motionStiff * 0.15
        }
        // stabilizeTime：刚重置时抑制速度突变
        if (stabilize > 0) {
          vv[0] *= 1 - stabilize * 0.85
          vv[1] *= 1 - stabilize * 0.85
          vv[2] *= 1 - stabilize * 0.85
        }
        const s = Math.hypot(vv[0], vv[1], vv[2])
        if (s > vmax) {
          const f = vmax / s
          vv[0] *= f; vv[1] *= f; vv[2] *= f
        }
      }
      for (let i = 0; i < n; i++) {
        if (pinned[i]) continue
        const p0 = x[i]
        const A0 = anchorOf(i)
        // 静止时点本来就可能"埋在"骨骼胶囊里（骨头在身体内部，布在表面）。
        // 记下这个初始穿透量，碰撞只阻止"比静止时更深"，否则每帧都在
        // 推出去—拉回来之间打架，静止也会抽搐（用户实测全身抽搐）。
        if (!st.pen0) st.pen0 = new Array(n).fill(null)
        for (let k = 0; k < caps.length; k++) {
          const c = closestOnSeg(p0, caps[k][0], caps[k][1])
          let dx = p0[0] - c[0]
          const dy = p0[1] - c[1]
          let dz = p0[2] - c[2]
          const d = Math.hypot(dx, dy, dz)
          if (st.pen0[i] === null) {
            st.pen0[i] = Math.max(0, collR - d)
          }
          const effR = Math.max(0.001, collR - st.pen0[i])
          // 点几乎压在骨线上时法线方向是噪声（1/0 放大），推一下方向随机 → 看起来就是抖。
          // 2mm 以内当作"已经贴住骨头"，不推。
          // 只有"比静止姿态还深 5mm 以上"才推（滞回）：
          // 静止时点本来就贴在骨头附近，把静止状态也当穿透会形成 60Hz 的推-拉循环。
          if (d > 0.002 && d < effR) {
            // 碰撞只做"挡住朝里的速度"，不移动位置：
            // 把点推到表面再让弹簧拉回来，是 60Hz 抽搐的来源（实测 17mm/帧）。
            // 速度投影不会注入能量，布只会贴/滑过表面，视觉上就是"没穿进去"。
            const vv = v[i]
            const nx = dx / d
            const ny = dy / d
            const nz = dz / d
            const vn = vv[0] * nx + vv[1] * ny + vv[2] * nz
            if (vn < 0) {
              vv[0] -= nx * vn
              vv[1] -= ny * vn
              vv[2] -= nz * vn
            }
            vv[0] *= 1 - friction * 0.2
            vv[1] *= 1 - friction * 0.2
            vv[2] *= 1 - friction * 0.2
          }
        }
        if (backstopOn) {
          // backstop 的本意是"别塌进骨头里"，不是"推离骨头"。
          // 数据里 backstopRadius 普遍是 10（不是米），以前我按 12cm 夹，
          // 结果每一块带 backstop 的布都被硬推到离骨头 12cm 外 —— 位置全错。
          // 正确做法：只保留一个小的"骨头半径"，而且绝不推到比静止时还远。
          const boneR = backR > 1 ? 0.02 : Math.min(0.02, Math.max(0, backR))
          const restD = Math.hypot(restN[i][0] - A0[0], restN[i][1] - A0[1], restN[i][2] - A0[2])
          const minD = Math.min(restD, Math.max(0.004, backD) + boneR)
          let dx = p0[0] - A0[0]
          const dy = p0[1] - A0[1]
          let dz = p0[2] - A0[2]
          const d = Math.hypot(dx, dy, dz)
          if (d > 1e-6 && d < minD) {
            const f = minD / d
            p0[0] = A0[0] + dx * f
            p0[1] = A0[1] + dy * f
            p0[2] = A0[2] + dz * f
          }
        }
        if (angleLimOn && angleLimRad > 0) {
          let dx = p0[0] - A0[0]
          const dy = p0[1] - A0[1]
          let dz = p0[2] - A0[2]
          const dl = Math.hypot(dx, dy, dz)
          const r0 = restN[i]
          let rx = r0[0] - A0[0]
          const ry = r0[1] - A0[1]
          let rz = r0[2] - A0[2]
          const rl = Math.hypot(rx, ry, rz)
          if (dl > 1e-6 && rl > 1e-6) {
            const dot = (dx * rx + dy * ry + dz * rz) / (dl * rl)
            const ang = Math.acos(Math.max(-1, Math.min(1, dot)))
            if (ang > angleLimRad) {
              const t = angleLimK * (1 - angleLimRad / ang)
              p0[0] += (A0[0] + rx / rl * dl - p0[0]) * t
              p0[1] += (A0[1] + ry / rl * dl - p0[1]) * t
              p0[2] += (A0[2] + rz / rl * dl - p0[2]) * t
            }
          }
        }
        if (Number.isFinite(maxDist)) {
          let dx = p0[0] - A0[0]
          const dy = p0[1] - A0[1]
          let dz = p0[2] - A0[2]
          const d = Math.hypot(dx, dy, dz)
          if (d > maxDist) {
            const f = maxDist / d
            p0[0] = A0[0] + dx * f
            p0[1] = A0[1] + dy * f
            p0[2] = A0[2] + dz * f
          }
        }
      }
      // 自碰撞：同一块布上过近的点互相推开（selfThickness / selfMode）
      if (selfMode > 0 && selfThick > 0 && n > 2) {
        for (let e = 0; e < edges.length; e++) {
          const ia = edges[e][0]
          const ib = edges[e][1]
          if (pinned[ia] || pinned[ib]) continue
          const a = x[ia]
          const b = x[ib]
          const dx = b[0] - a[0]
          const dy = b[1] - a[1]
          const dz = b[2] - a[2]
          const d = Math.hypot(dx, dy, dz)
          if (d > 1e-6 && d < selfThick) {
            const f = (selfThick - d) / d * 0.5
            a[0] -= dx * f; a[1] -= dy * f; a[2] -= dz * f
            b[0] += dx * f; b[1] += dy * f; b[2] += dz * f
          }
        }
      }

    }

    function Preview(props) {
      const { char, comps, targets, active, setActive, toggleName, edits } = props
      const canvasRef = useRef(null)
      const [data, setData] = useState(null)
      const [err, setErr] = useState('')
      const [busy, setBusy] = useState(false)
      const [motion, setMotion] = useState('sway')
      const [amp, setAmp] = useState(1)
      const [ab, setAb] = useState('cur')
      const [windOn, setWindOn] = useState(0)
      PREVIEW_WIND = windOn
      const [soft, setSoft] = useState(() => {
        try {
          const v = Number(localStorage.getItem('ct.soft'))
          return Number.isFinite(v) && v > 0 ? v : 1
        } catch { return 1 }
      })
      PREVIEW_SOFT = soft
      const [view, setView] = useState('front')
      const [cam, setCam] = useState({ yaw: 0, pitch: 0.02, zoom: 240, panX: 0, panY: 0, focusY: 1.1 })
      const [stat, setStat] = useState({ max: 0, sim: 0, diff: 0, cap: false, frame: 0 })
      const [showBones, setShowBones] = useState(false)
      // 首次读包可能要几十秒（缓存搬到别的盘就要重建）：显示秒数，
      // 让用户知道是在读而不是卡死（实测"一直显示正在从包体读骨架和粒子"就是它）。
      const [waited, setWaited] = useState(0)
      useEffect(() => {
        if (!busy) { setWaited(0); return undefined }
        const t0 = Date.now()
        const timer = setInterval(() => setWaited(Math.round((Date.now() - t0) / 1000)), 500)
        return () => clearInterval(timer)
      }, [busy])
      const hbRef = useRef(0)          // 心跳计数：每 ~2 秒记一条，用来实测"点到底动没动"
      const camRef = useRef(cam)
      camRef.current = cam
      const motionRef = useRef(motion)
      motionRef.current = motion
      const abRef = useRef(ab)
      abRef.current = ab
      const partsRef = useRef([])       // 运行期粒子（含两套状态）
      const tRef = useRef(0)
      const frameRef = useRef(0)
      const hoverRef = useRef(null)
      const dragRef = useRef(null)
      const propsRef = useRef({})
      propsRef.current = { targets, active, edits, comps }

      const load = useCallback(async (force) => {
        if (!char) return
        setBusy(true)
        setErr('')
        try {
          const res = await call({ action: force ? 'boneRefresh' : 'bone', char })
          if (!res.ok) { setErr(res.error || '读取预览数据失败'); return }
          setData(res.preview)
        } catch (e) {
          setErr(`取预览数据出错：${e.message}`)
        } finally {
          setBusy(false)
        }
      }, [char])

      // 没有组件就不用取预览（也避免索引还没就绪时白扫一趟，把 worker 占住十几秒）
      useEffect(() => {
        setData(null)
        if (char && comps && comps.length) load(false)
      }, [char, load, comps])

      // 一块布自己的"特征间距"（粒子两两最近距离的中位数）。
      // 用途：引擎里的 springLimit/maxDistance 是绝对值（米），直接当米用在预览里，
      // 6cm 的胸部给 0.26 就等于允许它飞 26cm —— 点阵会直接炸开，预览就废了。
      // 预览只用来看"相对强弱"，所以位移上限按这块自己的间距封顶。
      const spacingOf = (pts) => {
        const arr = (pts || []).slice(0, 64)
        if (arr.length < 2) return 0.05
        const ds = []
        for (let i = 0; i < arr.length; i++) {
          let best = Infinity
          for (let j = 0; j < arr.length; j++) {
            if (i === j) continue
            const d = Math.hypot(arr[i][0] - arr[j][0], arr[i][1] - arr[j][1], arr[i][2] - arr[j][2])
            if (d > 1e-9 && d < best) best = d
          }
          if (Number.isFinite(best)) ds.push(best)
        }
        if (!ds.length) return 0.05
        ds.sort((a, b) => a - b)
        return ds[Math.floor(ds.length / 2)]
      }

      // 数据或角色变了 → 重建运行期粒子
      useEffect(() => {
        if (!data || !data.pieces) { partsRef.current = []; return }
        const byName = new Map(comps.map((c) => [c.name, c]))
        let budget = PREVIEW_CAP
        const parts = data.pieces.map((p, i) => {
          const comp = byName.get(p.name) || {}
          const n = p.particles.length
          const take = Math.max(0, Math.min(n, budget))
          budget -= take
          // 连接关系由后端按 maxConnectionDistance 算好；老的缓存没有就从几何现算
          const fallback = (!p.links || !p.bends) ? makeLinks(p.particles.slice(0, take)) : null
          const trimE = (arr) => (arr || []).filter((e) => e[0] < take && e[1] < take)
          // 固定点由后端按布料类型算好（MeshCloth 用粒子属性；BoneCloth/BoneSpring
          // 用骨骼层级，只钉根骨）。前端以前自己猜"放开最后一个点"，结果 2 点胸能动、
          // 4 点胸一半焊死，同一类东西两种表现——这里不再猜。
          const isSpring2 = !!(p.clothType === 10 || p.magic === 3)
          // 骨骼弹簧（胸部这类）的点**不能当固定点**：它们本来就是一串弹簧骨的骨尖，
          // 互相之间有连线，应该各自滞后、互相带着晃。全钉成固定点 = 胸部没有物理。
          // 现在只给它们一根"回到自己骨尖"的弹簧（restN 就是骨尖，offset 基本为 0）。
          // 骨弹块走"固定点 + 欠阻尼振子"：位置级跟随虽然稳，但把速度也抹平了，
          // 落地后完全没有回弹（用户：头部压根没有回弹动作）。
          const pinned = (p.pinned || p.particles.map(() => true)).slice(0, take)
          const boneParent = data.bones.map((b) => (b.parent === undefined || b.parent === null ? -1 : b.parent))
          const makeState = () => ({
            x: p.particles.slice(0, take).map((q) => q.slice()),
            xp: p.particles.slice(0, take).map((q) => q.slice()),
            v: p.particles.slice(0, take).map(() => [0, 0, 0]),
          })
          return {
            id: p.name,
            name: p.name,
            suffix: p.suffix,
            region: p.region || '',
            color: PIECE_COLORS[i % PIECE_COLORS.length],
            rest: p.particles,
            off: (p.offsets || []).slice(0, take),
            anchor: (p.anchors || []).slice(0, take),
            pinned,
            bones: data.bones.map((b) => b.pos),
            boneSet: pieceBones(p.anchors || [], boneParent, data.bones.map((b) => b.name || '')),
            boneParent,
            n,
            take,
            // 骨骼弹簧的末端不能跟锚点绑死：兜底连线会把末端拴在第一根骨上，
            // 于是它只能绕着锚点打转（看起来像被钉住转圈，不像布）。
            // 去掉这条人工约束，末端只受弹簧/阻尼/重力，才会跟着身体滞后地摆。
            edges: (fallback ? fallback.edges : trimE(p.links)).filter((e) => !(isSpring2 && e[3])),
            bends: (fallback ? fallback.bends : trimE(p.bends)).filter((e) => !(isSpring2 && e[3])),
            cur: makeState(),
            ref: makeState(),
            magic: p.magic,
            pinRule: p.pinRule || '',
            // 注意：这一步漏过一次——后端算了 softPin，但没传进运行期粒子，
            // 求解器里 p.softPin 永远是 undefined，于是"软固定"完全没生效（0.1.39 的坑）。
            softPin: (p.softPin || []).slice(0, take),
            invMass: (p.invMass || []).slice(0, take),
            spring2: isSpring2,
            spacing: spacingOf(p.particles.slice(0, take)),
            comp,
            defaults: comp.defaults || p.factory || {},
            params: comp.params || p.params || {},
          }
        })
        partsRef.current = parts
        if (typeof window !== 'undefined' && window.__CT_TEST__) window.__CT_TEST__.parts = parts
        setStat((s) => ({ ...s, cap: budget < 0 }))
        // 重新框一下镜头
        fitAll(parts)
      }, [data, comps])

      // 一块布"管哪些骨"：pinned 粒子的 anchor，加上它们的整棵子树。
      // 裙子/头发都是一条条骨链（LeftClothSkirtD01→D02→…），只取 anchor 会漏掉子节，
      // 跟着动的范围就被切碎了；扩到子树刚刚好，也不会跑到别的部位去。
      function pieceBones(anchors, parent, names) {
        const kids = new Map()
        for (let i = 0; i < parent.length; i++) {
          const pa = parent[i]
          if (pa < 0) continue
          const arr = kids.get(pa)
          if (arr) arr.push(i)
          else kids.set(pa, [i])
        }
        const out = new Set()
        const stack = []
        for (const a of anchors || []) {
          if (a >= 0 && !out.has(a)) { out.add(a); stack.push(a) }
        }
        while (stack.length) {
          const ks = kids.get(stack.pop())
          if (!ks) continue
          for (const c of ks) {
            if (out.has(c)) continue
            out.add(c)
            stack.push(c)
          }
        }
        // 同族的骨也带上：头发/裙子是一条条链（RightHairFront[A-E]01…），
        // 锚点只标了其中几根，光看子树会漏掉旁边那条链（发饰 hair_003_* 就整块不动）。
        // 只认"够长"的族名，否则 'Head' 这种会把整颗头都算进来。
        const fams = new Set()
        for (const idx of out) {
          const nm = names[idx] || ''
          const m = nm.match(/^(.*?)[A-Z]?\d+$/)
          if (m && m[1].length >= 8) fams.add(m[1])
        }
        if (fams.size) {
          for (let i = 0; i < names.length; i++) {
            const nm = names[i] || ''
            if (!nm) continue
            for (const f of fams) {
              if (nm.startsWith(f)) { out.add(i); break }
            }
          }
        }
        return out
      }

      const allPts = (parts) => {
        const out = []
        for (const p of parts) for (const q of p.rest) out.push(q)
        return out
      }

      const fitAll = (parts) => {
        const pts = allPts(parts || partsRef.current)
        if (!pts.length) return
        let lo = 1e9
        let hi = -1e9
        let loX = 1e9
        let hiX = -1e9
        for (const q of pts) {
          lo = Math.min(lo, q[1]); hi = Math.max(hi, q[1])
          loX = Math.min(loX, q[0]); hiX = Math.max(hiX, q[0])
        }
        const canvas = canvasRef.current
        const H = canvas ? canvas.clientHeight || 520 : 520
        const W = canvas ? canvas.clientWidth || 420 : 420
        const h = Math.max(0.25, hi - lo)
        const w = Math.max(0.25, hiX - loX)
        const zoom = Math.min(H * 0.8 / h, W * 0.9 / w)
        setCam((c) => ({ ...c, zoom, panX: 0, panY: 0, focusY: (lo + hi) / 2 }))
      }

      const fitChest = () => {
        const parts = partsRef.current.filter((p) => /胸|肩/.test(p.region))
        if (!parts.length) { fitAll(); return }
        const pts = allPts(parts)
        let lo = 1e9; let hi = -1e9
        for (const q of pts) { lo = Math.min(lo, q[1]); hi = Math.max(hi, q[1]) }
        const canvas = canvasRef.current
        const H = canvas ? canvas.clientHeight || 520 : 520
        const h = Math.max(0.12, hi - lo)
        setCam((c) => ({ ...c, zoom: Math.min(900, H * 0.55 / h), panX: 0, panY: 0, focusY: (lo + hi) / 2 }))
      }

      const fitActive = () => {
        const p = partsRef.current.find((q) => q.name === active)
        if (!p) { fitAll(); return }
        let lo = 1e9; let hi = -1e9; let loX = 1e9; let hiX = -1e9
        for (const q of p.rest) {
          lo = Math.min(lo, q[1]); hi = Math.max(hi, q[1])
          loX = Math.min(loX, q[0]); hiX = Math.max(hiX, q[0])
        }
        const canvas = canvasRef.current
        const H = canvas ? canvas.clientHeight || 520 : 520
        const W = canvas ? canvas.clientWidth || 420 : 420
        setCam((c) => ({
          ...c,
          zoom: Math.min(900, Math.min(H * 0.6 / Math.max(0.1, hi - lo), W * 0.6 / Math.max(0.1, hiX - loX))),
          panX: 0, panY: 0, focusY: (lo + hi) / 2,
        }))
      }

      // 主动画循环：算 + 画。React 只负责重绘界面文字，粒子在 ref 里跑。
      useEffect(() => {
        const canvas = canvasRef.current
        if (!canvas) return undefined
        let raf = 0
        let last = 0
        const draw = (now) => {
          raf = requestAnimationFrame(draw)
          const parts = partsRef.current
          const dpr = Math.min(2, window.devicePixelRatio || 1)
          const W = canvas.clientWidth
          const H = canvas.clientHeight
          if (canvas.width !== Math.floor(W * dpr) || canvas.height !== Math.floor(H * dpr)) {
            canvas.width = Math.floor(W * dpr)
            canvas.height = Math.floor(H * dpr)
          }
          const ctx = canvas.getContext('2d')
          ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
          ctx.clearRect(0, 0, W, H)
          if (!parts.length) return
          const dt = last ? Math.min(0.05, (now - last) / 1000) : 0
          last = now
          tRef.current += dt
          frameRef.current += 1
          const body = bodyState(motionRef.current, tRef.current, amp)
          const live = propsRef.current
          // 心跳：2D/3D 都记，每 ~2 秒一条，最多 6 条。用来实测"点到底动没动"。
          hbRef.current = (hbRef.current || 0) + 1
          if (hbRef.current % 120 === 0) {
            window.__ctHbN = (window.__ctHbN || 0) + 1
            if (window.__ctHbN <= 6) {
              const per = parts.map((p) => {
                let mx = 0
                for (let i = 0; i < (p.take || 0); i++) {
                  const q = p.rest[i]
                  const c = p.cur.x[i]
                  if (!q || !c) continue
                  const d = Math.hypot(c[0] - q[0], c[1] - q[1], c[2] - q[2])
                  if (d > mx) mx = d
                }
                return p.name + '=' + (mx * 100).toFixed(1)
              }).join(' ')
              reportError('preview-heartbeat', new Error('模拟心跳'), {
                tag: 'v7', char, motion: motionRef.current, amp, dt: Number(dt.toFixed(4)),
                frames: frameRef.current,
                checked: (live.targets || []).length, comps: (live.comps || []).length,
                per,
              })
            }
          }
          const checked = new Set(live.targets || [])
          const compMap = new Map((live.comps || []).map((c) => [c.name, c]))
          // 组件还没到时别把整块布画成灰的：面板刚打开/刚切角色那几秒，
          // 用户正盯着这张图看，先按"全部选中"上色，comps 到了再按勾选走。
          const pendingComps = !(live.comps && live.comps.length)
          for (const p of parts) {
            // 没勾选的块也要一起算：否则别的块在动、它像被钉死一样杵着，
            // 看起来就像"有个点不动"。勾选只决定"用不用面板上的值"和亮度。
            const isOn = pendingComps || checked.has(p.name)
            // 以"界面上现在的值"为准（组件参数 + 面板里改过的），
            // 不能退回到预览缓存里的值：缓存是从**原始备份**读的，
            // 补丁打上去之后缓存不会变，于是就会出现"改了没反应"的偶发现象。
            const comp = compMap.get(p.name) || null
            const livePr = (comp && comp.params) || p.params || {}
            const edited = (live.edits && live.edits[p.name]) || null
            const pr = edited ? { ...livePr, ...edited } : livePr
            stepPiece(p, p.cur, pr, body, dt)
            if (abRef.current !== 'cur') {
              const base = (comp && comp.defaults) || p.defaults || {}
              const refPr = { ...pr, ...base }
              if (typeof window !== 'undefined' && window.__CT_DEBUG__) {
                window.__CT_DEBUG__.push({ name: p.name, curG: pr.gravity, refG: refPr.gravity, baseKeys: Object.keys(base).length, editG: (live.edits && live.edits[p.name] || {}).gravity })
              }
              stepPiece(p, p.ref, refPr, body, dt)
            }
          }
          // 投影
          const c = camRef.current
          const cy = Math.cos(c.yaw)
          const sy = Math.sin(c.yaw)
          const cp = Math.cos(c.pitch)
          const sp = Math.sin(c.pitch)
          const proj = (q) => {
            const x1 = q[0] * cy + q[2] * sy
            const z1 = -q[0] * sy + q[2] * cy
            const y1 = q[1] - c.focusY
            const y2 = y1 * cp - z1 * sp
            const z2 = y1 * sp + z1 * cp
            return [W / 2 + x1 * c.zoom + c.panX, H / 2 - y2 * c.zoom + c.panY, z2]
          }
          const hovered = hoverRef.current
          const activeName = live.active
          // 骨头（默认不画，点了才显示；只画被勾选块用到的锚点骨）
          if (showBones) {
            ctx.strokeStyle = 'rgba(148,163,184,0.35)'
            ctx.lineWidth = 1
            for (const p of parts) {
              const set = new Set(p.anchor.slice(0, p.take))
              for (const bi of set) {
                const bonePos = p.bones[bi]
                if (!bonePos) continue
                const q = anchorPos(bonePos, [0, 0, 0], body)
                const s = proj(q)
                ctx.beginPath()
                ctx.arc(s[0], s[1], 2, 0, 7)
                ctx.stroke()
              }
            }
          }
          let maxOff = 0
          let simN = 0
          // 对照模式下的"我的值 vs 原版"最大偏差：光靠眼睛看 1~2px 的位移差
          // 是分辨不出来的（用户实测"两者没有区别"），所以把差值量出来显示。
          let refDiff = 0
          // 偏移量要量"布料被拉离刚体位姿多远"，不能把身体转动本身算进去，
          // 否则数字一大半是整个人在转，看不出布料参数的影响。
          const bCa = Math.cos(body.a)
          const bSa = Math.sin(body.a)
          for (const p of parts) {
            const isOn = pendingComps || checked.has(p.name)
            const isActive = p.name === activeName
            const isHover = p.name === hovered
            const st = p.cur
            for (let i = 0; i < p.take; i++) {
              const q = st.x[i]
              const s = proj(q)
              const r0 = p.rest[i]
              const rx = r0[0] * bCa + r0[2] * bSa + (body.bx || 0)
              const rz = -r0[0] * bSa + r0[2] * bCa + (body.bz || 0)
              const ry = r0[1] + body.by
              const dRest = Math.hypot(q[0] - rx, q[1] - ry, q[2] - rz)
              if (isOn) {
                if (dRest > maxOff) maxOff = dRest
                simN++
                if (abRef.current !== 'cur' && p.ref) {
                  const q2 = p.ref.x[i]
                  const d2 = Math.hypot(q[0] - q2[0], q[1] - q2[1], q[2] - q2[2])
                  if (d2 > refDiff) refDiff = d2
                }
              }
              const size = isActive ? 3.4 : (isHover ? 3 : 2.4)
              // 没勾选的块不能糊成一团：深色底上用近白 + 较高不透明度，
              // 一眼能看出"这里还有块布，只是没参与编辑"
              ctx.globalAlpha = isOn ? 0.95 : 0.62
              ctx.fillStyle = isOn ? p.color : 'rgba(226,232,240,0.95)'
              ctx.beginPath()
              ctx.arc(s[0], s[1], size, 0, 7)
              ctx.fill()
              // 固定在骨头上的点画个细环：它只在身体动时跟着走，
              // 物理参数再改也不会让它多动。分清楚了才不会以为"有块点坏了"
              if (isOn && p.pinned[i]) {
                ctx.globalAlpha = 0.8
                ctx.strokeStyle = p.color
                ctx.lineWidth = 1
                ctx.beginPath()
                ctx.arc(s[0], s[1], size + 2.4, 0, 7)
                ctx.stroke()
              }
              if (isActive) {
                ctx.globalAlpha = 0.9
                ctx.strokeStyle = 'rgba(15,23,42,0.85)'
                ctx.lineWidth = 1
                ctx.stroke()
              }
            }
            // 骨点之间的插值点：BoneCloth 的布料是"网格蒙皮跟着骨走"，
            // 只画骨点看着像一串珠子。在两两之间插两个点，再连一层很淡的连线，
            // 才看得出是一张布。只在勾选的块上画，太密的网络不画（省得糊成一片）。
            // 骨骼弹簧（BoneSpring）只有一两根骨，本来就没有网格拓扑：
            // 给它画"骨与骨的连线"就是凭空造出一条横线（胸口那两个点就是这么来的）
            const edges = (p.clothType === 10 ? [] : (p.edges || [])).filter((e) => !e[3])
            if (isOn && edges.length && edges.length <= 700) {
              // 先铺一层极淡的拓扑线，把"面"的感觉带出来
              ctx.globalAlpha = isActive ? 0.22 : 0.15
              ctx.strokeStyle = p.color
              ctx.lineWidth = 1.5
              for (const e of edges) {
                const ia = e[0]
                const ib = e[1]
                if (ia >= p.take || ib >= p.take) continue
                const sa = proj(st.x[ia])
                const sb = proj(st.x[ib])
                ctx.beginPath()
                ctx.moveTo(sa[0], sa[1])
                ctx.lineTo(sb[0], sb[1])
                ctx.stroke()
              }
              ctx.globalAlpha = isActive ? 0.62 : 0.45
              ctx.fillStyle = p.color
              for (const e of edges) {
                const ia = e[0]
                const ib = e[1]
                if (ia >= p.take || ib >= p.take) continue
                const qa = st.x[ia]
                const qb = st.x[ib]
                for (const t of [0.25, 0.5, 0.75]) {
                  const sp = proj([
                    qa[0] + (qb[0] - qa[0]) * t,
                    qa[1] + (qb[1] - qa[1]) * t,
                    qa[2] + (qb[2] - qa[2]) * t,
                  ])
                  ctx.beginPath()
                  ctx.arc(sp[0], sp[1], 1.6, 0, 7)
                  ctx.fill()
                }
              }
            }
            ctx.globalAlpha = 1
            // 原版对照：空心圈
            if (isOn && abRef.current !== 'cur' && p.ref) {
              const st2 = p.ref
              // 差异连线：两个状态重合时看不见，差开就有条细线，
              // 不然 1~3px 的位移差人眼根本分辨不出来
              ctx.strokeStyle = 'rgba(148,163,184,0.45)'
              ctx.lineWidth = 1
              for (let i = 0; i < p.take; i++) {
                const a1 = proj(st.x[i])
                const a2 = proj(st2.x[i])
                if (Math.abs(a1[0] - a2[0]) + Math.abs(a1[1] - a2[1]) < 0.6) continue
                ctx.beginPath()
                ctx.moveTo(a1[0], a1[1])
                ctx.lineTo(a2[0], a2[1])
                ctx.stroke()
              }
              ctx.strokeStyle = 'rgba(248,250,252,0.85)'
              for (let i = 0; i < p.take; i++) {
                const s = proj(st2.x[i])
                ctx.beginPath()
                ctx.arc(s[0], s[1], 2.6, 0, 7)
                ctx.stroke()
              }
            }
          }
          // 朝向罗盘：右下角画 +X 和 +Z（角色正面）两个方向，一眼看出现在看的是正脸还是侧面
          {
            const dir = (dx, dy, dz, len) => {
              const x1 = dx * cy + dz * sy
              const z1 = -dx * sy + dz * cy
              const y2 = dy * cp - z1 * sp
              return [x1 * len, -y2 * len]
            }
            const gx = W - 44
            const gy = H - 40
            ctx.globalAlpha = 0.85
            ctx.lineWidth = 1.5
            const ax = dir(1, 0, 0, 20)
            ctx.strokeStyle = 'rgba(148,163,184,0.9)'
            ctx.beginPath()
            ctx.moveTo(gx, gy)
            ctx.lineTo(gx + ax[0], gy + ax[1])
            ctx.stroke()
            const az = dir(0, 0, 1, 20)
            ctx.strokeStyle = 'rgba(56,189,248,0.95)'
            ctx.beginPath()
            ctx.moveTo(gx, gy)
            ctx.lineTo(gx + az[0], gy + az[1])
            ctx.stroke()
            ctx.font = '10px sans-serif'
            ctx.fillStyle = 'rgba(148,163,184,0.95)'
            ctx.fillText('X', gx + ax[0] * 1.35, gy + ax[1] * 1.35 + 3)
            ctx.fillStyle = 'rgba(56,189,248,0.95)'
            ctx.fillText('前', gx + az[0] * 1.35 - 3, gy + az[1] * 1.35 + 3)
            ctx.globalAlpha = 1
          }
          if (frameRef.current % 12 === 0) {
            setStat((s) => (s.max === maxOff && s.sim === simN && s.diff === refDiff
              && s.frame === frameRef.current
              ? s : { ...s, max: maxOff, sim: simN, diff: refDiff, frame: frameRef.current }))
          }
        }
        raf = requestAnimationFrame(draw)
        return () => cancelAnimationFrame(raf)
      }, [showBones, amp, data])

      // 交互：点选 / 悬停 / 滚轮缩放 / 拖拽平移 / 双击复位
      useEffect(() => {
        const canvas = canvasRef.current
        if (!canvas) return undefined
        const pick = (clientX, clientY) => {
          const rect = canvas.getBoundingClientRect()
          const mx = clientX - rect.left
          const my = clientY - rect.top
          const W = rect.width
          const H = rect.height
          const c = camRef.current
          const cy = Math.cos(c.yaw)
          const sy = Math.sin(c.yaw)
          const cp = Math.cos(c.pitch)
          const sp = Math.sin(c.pitch)
          const proj = (q) => {
            const x1 = q[0] * cy + q[2] * sy
            const z1 = -q[0] * sy + q[2] * cy
            const y1 = q[1] - c.focusY
            const y2 = y1 * cp - z1 * sp
            return [W / 2 + x1 * c.zoom + c.panX, H / 2 - y2 * c.zoom + c.panY]
          }
          const parts = partsRef.current
          const live = propsRef.current
          const checked = new Set(live.targets || [])
          let best = 10 * 10
          let hit = null
          for (const p of parts) {
            if (!checked.has(p.name)) continue
            for (let i = 0; i < p.take; i++) {
              const s = proj(p.cur.x[i])
              const d = (s[0] - mx) ** 2 + (s[1] - my) ** 2
              if (d < best) { best = d; hit = p.name }
            }
          }
          return hit
        }
        const onDown = (e) => {
          dragRef.current = { x: e.clientX, y: e.clientY, panX: camRef.current.panX, panY: camRef.current.panY, moved: false }
        }
        const onMove = (e) => {
          const d = dragRef.current
          if (d) {
            const dx = e.clientX - d.x
            const dy = e.clientY - d.y
            if (Math.abs(dx) + Math.abs(dy) > 3) d.moved = true
            if (d.moved) {
              setCam((c) => ({ ...c, panX: d.panX + dx, panY: d.panY + dy }))
              return
            }
          }
          const hit = pick(e.clientX, e.clientY)
          hoverRef.current = hit
        }
        const onUp = (e) => {
          const d = dragRef.current
          dragRef.current = null
          if (d && d.moved) return
          // 只有真的在画布里左键松开才算点选；鼠标划出画布、滚轮缩放
          // 都不该改当前在调的块（以前 mouseleave 也走这里，一挪鼠标就跳到别的块）
          if (e && typeof e.button === 'number' && e.button !== 0) return
          const hit = pick(e.clientX, e.clientY)
          if (hit) setActive(hit)
        }
        const onLeave = () => {
          // 把鼠标移出去只清拖拽/悬停，绝不能当成"点了一下"
          dragRef.current = null
          hoverRef.current = null
        }
        const onWheel = (e) => {
          e.preventDefault()
          const rect = canvas.getBoundingClientRect()
          const mx = e.clientX - rect.left
          const my = e.clientY - rect.top
          setCam((c) => {
            const k = Math.exp(-e.deltaY * 0.0016)
            const zoom = Math.max(60, Math.min(1400, c.zoom * k))
            const f = zoom / c.zoom
            return { ...c, zoom, panX: mx - (mx - c.panX) * f, panY: my - (my - c.panY) * f }
          })
        }
        const onDbl = () => fitAll()
        canvas.addEventListener('mousedown', onDown)
        canvas.addEventListener('mousemove', onMove)
        canvas.addEventListener('mouseup', onUp)
        canvas.addEventListener('mouseleave', onLeave)
        canvas.addEventListener('wheel', onWheel, { passive: false })
        canvas.addEventListener('dblclick', onDbl)
        return () => {
          canvas.removeEventListener('mousedown', onDown)
          canvas.removeEventListener('mousemove', onMove)
          canvas.removeEventListener('mouseup', onUp)
          canvas.removeEventListener('mouseleave', onLeave)
          canvas.removeEventListener('wheel', onWheel)
          canvas.removeEventListener('dblclick', onDbl)
        }
      }, [])

      const applyView = (k) => {
        const v = VIEWS.find((x) => x[0] === k) || VIEWS[0]
        setView(v[0])
        setCam((c) => ({ ...c, yaw: v[2] }))
      }

      // 已经改过、但预览不模拟的参数 —— 明确告诉用户，别让人对着没反应的画面调半天
      const edComp = (comps || []).find((c) => c.name === active)
      const edNow = (edits && edits[active]) || null
      const edBase = (edComp && edComp.params) || {}
      const nosim = edNow
        ? Object.keys(edNow).filter((k) => !SIM_KEYS.has(k) && edNow[k] !== edBase[k])
        : []

      const pieces = partsRef.current
      const checkedN = pieces.filter((p) => (targets || []).includes(p.name)).length
      const cappedList = pieces.filter((p) => p.take < p.n)
      // 可动点 = 没被钉在骨头上的点。全是固定点的块（比如只有 2 个点的系带）
      // 物理参数怎么改都不会动，必须明说，不然看着就是"预览坏了"
      const freeOf = (p) => (p.pinned ? p.pinned.reduce((a, b) => a + (b ? 0 : 1), 0) : p.n)
      const noMovers = pieces.filter((p) => (targets || []).includes(p.name) && freeOf(p) === 0)
      const spring2s = pieces.filter((p) => (targets || []).includes(p.name) && p.spring2)

      const legend = pieces.length ? h('div', { className: 'ct-legend' },
        pieces.map((p) => h('button', {
          key: p.id,
          className: 'ct-legend-item',
          'data-on': (targets || []).includes(p.name) ? '1' : '0',
          'data-active': p.name === active ? '1' : '0',
          title: `${p.name} · ${p.region} · ${p.n} 粒子，其中 ${freeOf(p)} 个可动`
            + `（固定点规则：${p.pinRule || 'unknown'}）`,
          onClick: () => setActive(p.name),
          onDoubleClick: () => { toggleName(p.name); fitActive() },
          onMouseEnter: () => { hoverRef.current = p.name },
          onMouseLeave: () => { hoverRef.current = null },
        },
        h('i', { style: { background: p.color } }),
        h('span', null, p.suffix || p.name),
        h('span', { className: 'ct-hint' }, freeOf(p) === 0
          ? `全固定 ${p.n}`
          : `根 ${p.n - freeOf(p)} / 动 ${freeOf(p)}`))),
      ) : null

      return h('div', { className: 'ct-card ct-preview-card' },
        h('div', { className: 'ct-bar' },
          h('div', { className: 'ct-h2', style: { margin: 0 } }, '预览'),
          h('span', { className: 'ct-hint' }, data
            ? `${data.pieces.length} 块 · ${stat.sim || 0} 粒子在动 · ${(VIEWS.find((v) => v[0] === view) || VIEWS[0])[1]}`
            : ''),
          h('button', {
            className: 'ct-btn', disabled: busy || !char,
            onClick: () => load(true),
            title: '包更新过、或者粒子位置看着不对时重建缓存',
          }, busy ? '读取中…' : '重读'),
          h('button', { className: 'ct-btn', onClick: () => setShowBones((v) => !v) },
            showBones ? '隐藏骨头' : '显示骨头')),
          h('span', { className: 'ct-hint' }, '画面'),
        h('div', { className: 'ct-preview-wrap' },
          h('canvas', {
            ref: canvasRef,
            className: 'ct-preview-canvas',
          }),
          err ? h('div', { className: 'ct-preview-err' }, err) : null,
          !data && !err && char ? h('div', { className: 'ct-preview-err' },
            busy
              ? `正在从包体读骨架和粒子… ${waited}s`
                + (waited >= 8 ? '\n首次读包要解 5MB 的包体，慢是正常的（换过缓存目录后会重来一次）' : '')
              : '准备中…') : null,
          !char ? h('div', { className: 'ct-preview-err' }, '先在上面选一个角色') : null,
        ),
        h('div', { className: 'ct-bar ct-preview-bar' },
          h('span', { className: 'ct-hint' }, '动作'),
          MOTIONS.map(([k, t]) => h('button', {
            key: k,
            className: 'ct-btn ct-btn-mini',
            'data-on': motion === k ? '1' : '0',
            onClick: () => { setMotion(k); tRef.current = 0 },
          }, t)),
          h('span', { className: 'ct-hint' }, '环=固定点'),
          h('span', { className: 'ct-hint' }, '幅度'),
          h('input', {
            type: 'range', min: 0, max: 2, step: 0.05, value: amp,
            className: 'ct-preview-amp',
            onChange: (e) => setAmp(Number(e.target.value)),
          }),
        ),
        h('div', { className: 'ct-bar ct-preview-bar' },
          h('span', { className: 'ct-hint' }, '视角'),
          VIEWS.map(([k, t]) => h('button', {
            key: k,
            className: 'ct-btn ct-btn-mini',
            'data-on': view === k ? '1' : '0',
            onClick: () => applyView(k),
          }, t)),
          h('span', { className: 'ct-hint' }, '蓝箭头=角色正面'),
        ),
        h('div', { className: 'ct-bar ct-preview-bar' },
          h('span', { className: 'ct-hint', title: '只影响 2D 预览的软硬，不会写进游戏。觉得"像弹簧"就往柔软拖，"太软乱飘"就往硬拖。' }, '柔软度'),
          h('input', {
            type: 'range', min: 0.2, max: 3, step: 0.1,
            style: { width: '110px' },
            value: soft,
            onChange: (e) => {
              const v = Number(e.target.value)
              setSoft(v)
              PREVIEW_SOFT = v
              try { localStorage.setItem('ct.soft', String(v)) } catch { /* ignore */ }
            },
          }),
          h('span', { className: 'ct-hint' }, soft.toFixed(1)),
          h('button', {
            className: 'ct-btn' + (windOn ? ' ct-btn-on' : ''),
            title: '预览是否吹风。关掉时静止的布料完全不动（方便看参数对静止姿态的影响）。',
            onClick: () => {
              const v = windOn ? 0 : 1
              setWindOn(v)
              PREVIEW_WIND = v
            },
          }, windOn ? '风：开' : '风：关'),
          h('span', { className: 'ct-hint' }, '对照'),
          AB_MODES.map(([k, t]) => h('button', {
            key: k,
            className: 'ct-btn ct-btn-mini',
            'data-on': ab === k ? '1' : '0',
            onClick: () => setAb(k),
          }, t)),
          h('span', { className: 'ct-hint' }, ab === 'compare' ? '实心=我的值，圈=原版' : ''),
        ),
        h('div', { className: 'ct-bar ct-preview-bar' },
          h('button', { className: 'ct-btn ct-btn-mini', onClick: () => fitAll() }, '全身'),
          h('button', { className: 'ct-btn ct-btn-mini', onClick: fitChest }, '胸口'),
          h('button', { className: 'ct-btn ct-btn-mini', disabled: !active, onClick: fitActive }, '选中块'),
          h('span', { className: 'ct-hint' }, `勾选 ${checkedN}/${pieces.length} 块 · 最大偏移 ${(stat.max * 100).toFixed(1)} cm`),
          ab !== 'cur'
            ? h('span', {
              className: 'ct-hint',
              style: { color: stat.diff * 100 >= 0.1 ? '#7dd3fc' : 'rgba(148,163,184,0.95)' },
              title: '勾选的块里，"我的值"和"原版"两颗点之间最大的直线距离。'
                + '小于 0.1cm 说明这组参数在预览里几乎不改变运动；'
                + '想确认某个参数有没有用，就只改它一个再看这个数。',
            }, `· 与原版偏差 ${(stat.diff * 100).toFixed(2)} cm`)
            : null,
          h('span', {
            className: 'ct-hint',
            title: '引擎里的 limitDistance/maxDistance 是绝对米数，直接当米用在预览里会把 6cm 的块甩到 20cm 外、点阵直接炸开。'
              + '所以预览把位移上限折算成"这块自己的粒子间距"（最多 2.2 个间距）。看相对强弱用，别拿这里的厘米去对游戏。',
          }, '· 位移按块的间距折算'),
        ),
        stat.cap || cappedList.length
          ? h('div', { className: 'ct-preview-warn' },
            `已超出模拟上限（${PREVIEW_CAP} 粒子）：勾了 ${checkedN} 块 / ${pieces.reduce((a, p) => a + p.n, 0)} 个粒子，只模拟前 ${PREVIEW_CAP} 个，其余画成灰点`,
            cappedList.length ? h('span', null, `　超限块：${cappedList.map((p) => p.suffix).join('、')}`) : null)
          : null,
        spring2s.length
          ? h('div', { className: 'ct-hint', style: { marginTop: 6 } },
            `${spring2s.map((p) => p.suffix || p.name).join('、')} 是骨骼弹簧（只有两根骨）：`
            + '数据里两个点都标成固定，游戏里是末端那根骨在摆、网格跟着骨走。'
            + '这里按"第一根固定、末端自由"近似，能看到摆和参数变化，幅度和真实蒙皮不完全等价。')
          : null,
        noMovers.length
          ? h('div', { className: 'ct-preview-warn' },
            `${noMovers.map((p) => p.suffix || p.name).join('、')} 这些块的点全是固定点（钉在骨头上），`
            + '没有可动粒子——物理参数改了也不会动，游戏里它们本来也是刚性的。'
            + '想调会动的那块，去看图例里 "可动/总" 不是 0 的块。')
          : null,
        nosim.length
          ? h('div', { className: 'ct-preview-warn' },
            `这几项改了预览也看不出来（求解器没有实现）：${nosim.slice(0, 8).join('、')}${nosim.length > 8 ? ' 等' : ''}`)
          : null,
        legend,
        h('div', { className: 'ct-hint', style: { marginTop: 6 } },
          '点阵位置来自包体里的骨骼绑定姿态；物理是弹簧-阻尼近似，趋势对、数值不等价。'),
      )
    }


    // 测试钩子：仅当页面显式设置 window.__CT_TEST__ 时才挂出来，
    // 正常人打开页面时这里是 undefined，不产生任何副作用。
    if (typeof window !== 'undefined' && window.__CT_TEST__) {
      window.__CT_TEST__.Preview = Preview
      window.__CT_TEST__.Section = Section
      window.__CT_TEST__.stepPiece = stepPiece
      window.__CT_TEST__.makeLinks = makeLinks
      window.__CT_TEST__.packExport = packExport
      window.__CT_TEST__.parseExport = parseExport
      window.__CT_TEST__.diffEdits = diffEdits
      window.__CT_TEST__.sigDraftReset = sigDraftReset
    }

    function Section() {
      const [status, setStatus] = useState(null)
      const [chars, setChars] = useState([])
      const [char, setChar] = useState(() => {
        try { return window.localStorage.getItem('cloth-studio.char') || '' } catch { return '' }
      })
      const [charQuery, setCharQuery] = useState('')
      const [names, setNames] = useState(() => {
        try { return JSON.parse(window.localStorage.getItem('cloth-studio.names') || '{}') } catch { return {} }
      })
      const [comps, setComps] = useState([])
      const [fold, setFold] = useState(readFold)
      const [ioNote, setIoNote] = useState('')
      const [gameRunning, setGameRunning] = useState(false)
      // 任何一处点了「丢弃草稿」，这里也要跟着清（否则自动落盘会把旧值写回去）
      useEffect(() => onDraftReset(() => {
        setEdits({})
        setCurveEdits({})
        setPendingAll([])
        draftWipeRef.current = null
        try {
          window.localStorage.removeItem(editsKey(charRef.current))
          window.localStorage.removeItem(`cloth-studio.curves.${charRef.current}`)
        } catch { /* ignore */ }
      }), [])
      // 别的标签页/窗口清过草稿：storage 事件只发给"别人"，正好用来同步
      useEffect(() => {
        const onStorage = (e) => {
          if (!e || e.key !== DRAFT_RESET_KEY) return
          setEdits({})
          setCurveEdits({})
          setPendingAll([])
        }
        if (!window.addEventListener) return undefined   // 测试外壳里的 window 没有事件
        window.addEventListener('storage', onStorage)
        return () => window.removeEventListener('storage', onStorage)
      }, [])
      const [pendingAll, setPendingAll] = useState([])
      // 导入是逐角色跑的（每个角色要读一次文件值才知道有没有差异），几十个角色要十几秒。
      // 没有进度的话既像"没反应"，也会让「安装全部」在导入中途就亮起来。
      const [importJob, setImportJob] = useState(null)      // { i, total, char }
      const [installJob, setInstallJob] = useState(null)     // { i, total, char }
      const [importResult, setImportResult] = useState(null) // { chars, hit, curveHit, stored, skipped }
      // 最近一次收到/确认过的"清空草稿"戳：draftSave 带上它，服务端对不上就拒收
      const draftWipeRef = React.useRef(null)
      const importRunRef = React.useRef(false)
      const installRunRef = React.useRef(false)
      const [confirmAll, setConfirmAll] = useState(false)
      const [confirmDanger, setConfirmDanger] = useState(null)   // 'revert' | 'restore' | 'rebuild' | null
      const [edits, setEdits] = useState({})
      // 文件现值：直接读游戏包里的值（不经过值表）。面板要能分清
      // "出厂值 / 文件里的值 / 面板上还没写入的值"三者
      const [fileVals, setFileVals] = useState({})
      // 异步回调（syncEdits）里拿不到最新的闭包值，用 ref 兜住
      const compsRef = React.useRef([])
      const editsRef = React.useRef({})
      const charRef = React.useRef('')
      charRef.current = char
      // 被"按文件刷新"冲掉的编辑快照，给撤销用
      const [undoSnap, setUndoSnap] = useState(null)
      // 基准值保存后 +1：自动分档卡靠它重算三档
      const [baseVer, setBaseVer] = useState(0)
      const [targets, setTargets] = useState([])
      const [active, setActive] = useState('')
      const [curveData, setCurveData] = useState(null)
      // 写完曲线要重读：否则"文件"那一侧还是写之前的样子，面板会一直标"已改/未写入"
      const [curveVer, setCurveVer] = useState(0)
      // 曲线的改动：{组件: {曲线key: {useCurve, value, keys:{i:{t,v}}}}}
      const [curveEdits, setCurveEdits] = useState({})
      const curveLoadedFor = React.useRef('')
      const [busy, setBusy] = useState(false)
      // 预览副本在 StreamingAssets 里，启动器按"文件大小"校验，长度一个字节都不能变；
      // 而那段被游戏压到零余量（实测改一个浮点就要 +18~83 字节），根本放不下。
      // 所以默认关闭：写了也不会被加载，还会让清单和文件对不上。
      const [syncPreview, setSyncPreview] = useState(() => readFlag('syncPreview', false))
      const [note, setNote] = useState('')
      // 游戏热更过：角色表/索引是按旧包扫的，得提醒重扫，不然面板看着正常、里面全是旧的
      const [gameNotice, setGameNotice] = useState('')
      const [error, setError] = useState('')
      const [budget, setBudget] = useState(null)
      const applyTimerRef = React.useRef(null)
      const [budgetBusy, setBudgetBusy] = useState(false)
      const budgetSeq = React.useRef(0)
      const budgetAbort = React.useRef(null)
      const budgetInflight = React.useRef(false)
      const budgetDirty = React.useRef(false)
      const budgetSig = React.useRef('')
      const budgetPending = React.useRef(0)
      const budgetRef = React.useRef(null)
      const [budgetTick, setBudgetTick] = React.useState(0)
      const [labelDraft, setLabelDraft] = useState('')
      const [tiers, setTiers] = useState(null)
      const [tierBusy, setTierBusy] = useState(false)

      const refreshPending = useCallback(() => {
        // 导入途中不要刷新待装列表：半份数据会让「安装全部」提前可用
        if (importRunRef.current) return
        const list = []
        try {
          for (let i = 0; i < window.localStorage.length; i++) {
            const k = window.localStorage.key(i)
            if (k && k.indexOf('cloth-studio.import.') === 0) list.push(k.slice('cloth-studio.import.'.length))
          }
        } catch { /* 读不到就不显示 */ }
        setPendingAll([...new Set(list)])
      }, [])

      // 只重新读"文件里现在是什么值"。
      // 安装/还原之后必须调它：fileVals 是"未写入"角标的比较基准，
      // 不刷新就会一直显示"改了没写进文件"（实际已经写进去了，要关页面再开才消失）。
      const refreshFileVals = useCallback(async (id) => {
        const target = id || charRef.current || undefined
        if (!target) return
        try {
          const fr = await call({ action: 'fileValues', char: target })
          if (fr && fr.ok) setFileVals(fr.values || {})
        } catch { /* 读不到就保留旧的，不至于把界面弄坏 */ }
      }, [])

      const refresh = useCallback(async (id) => {
        const target = id || charRef.current || undefined
        // 还没选角色时别查 state：worker 单线程，这个调用要扫包十几秒，
        // 会把后面的 chars/components 全堵住（实测：初始化刚完就卡在"载入"）
        const s = target ? await call({ action: 'state', char: target }) : { ok: true }
        // 不带 char 的响应里 entries/modified 都是空壳，拿它覆盖会显示成"状态未知"；
        // 只有带 char 的才是"这个角色"的真状态
        if (s && s.ok && s.char) setStatus(s)
        setGameRunning(!!(s && s.game_running))
        refreshPending()
        if (!s.ok) {
          setError(s.error || '宿主无响应')
          return
        }
        const c = await call({ action: 'chars' })
        if (c.ok) {
          setChars(c.chars)
          // 初始化/换数据目录之后角色表会变：当前选的角色要是已经不在了，
          // 就退回第一个，别留个"没有布料组件"的空面板（实测踩过）
          setChar((cur) => (cur && (c.chars || []).indexOf(cur) >= 0 ? cur : ((c.chars || [])[0] || '')))
          // 同一个角色也要重新灌一次：初始化刚跑完时组件/参数还是空的
          setDataVer((n) => n + 1)
        } else {
          setError(c.error || '读取角色失败')
        }
      }, [])

      // 首次初始化：克隆下来的仓库只有代码，角色表/预制体索引要从包体里扫出来。
      // 两条铁律（实测踩过）：
      //   1) 一进来就先盖住——worker 冷启动那十几秒里面板是空的，"看起来像坏了"
      //   2) 不替用户做决定——扫包要人点，别悄悄开始
      const [initState, setInitState] = useState({
        ok: true, pending: true, ready: false, running: false,
        stage: 'check', done: 0, total: 0, elapsed: 0, lines: [], artifacts: {},
      })
      const initAlive = useRef(null)
      const initFails = useRef(0)
      const initReady = !!initState.ready
      // 没在跑的时候可以把遮罩关掉（用户要看下面的界面），设置里还能再打开
      const [initClosed, setInitClosed] = useState(false)

      const initPoll = useCallback(async () => {
        if (!initAlive.current) return
        let st = null
        try { st = await call({ action: 'initStatus' }) } catch { /* 宿主还没起来 */ }
        if (!initAlive.current) return
        if (!st || !st.ok) {
          // 以前这里等 36 秒后 setInitState({ready:true}) —— 等于"界面自己弹走"，
          // worker 崩了（最常见是 python 缺 lz4）用户只能看到遮罩消失、什么都点不了。
          // 现在：**不放开界面**，把原因挂在初始化卡片里，同时继续慢慢重试（每 5 秒一次），
          // 用户装完 lz4 / 改完 python 配置，这边会自己接上。
          initFails.current += 1
          const raw = (st && st.error) || '宿主还没起来（worker 没响应）'
          const missingLz4 = /lz4/i.test(raw)
          const hint = missingLz4
            ? '缺 lz4：给解释器装一下（pip install lz4），或在配置里把 python 指到装了 lz4 的那个 python.exe。装好后这里会自动重试。'
            : '解析进程起不来。先看 %LOCALAPPDATA%\\cloth-studio\\logs\\host.log 最后几行；改完配置这里会自动重试。'
          setInitState((cur) => ({
            ...cur,
            pending: false,
            ready: false,          // 千万别置 true：置 true 遮罩就关了
            running: false,
            error: `读取运行状态失败（第 ${initFails.current} 次）：${raw}`,
            errorHint: hint,
          }))
          setTimeout(() => { initPoll() }, initFails.current < 3 ? 1500 : 5000)
          return
        }
        initFails.current = 0
        setInitState((cur) => ({
          ...cur, ...st, pending: false,
          // 以前这里写成 `st.ready ? false : !!st.running`：初始化完过一次之后
          // 再点"重新初始化"，轮询到第一帧就把 running 抹成 false 并停掉轮询，
          // 于是页面上什么都不会动（点了像没反应，实测）。跑没跑完只看 st.running。
          running: !!st.running,
        }))
        const g = st.game
        if (g && g.known && g.updated) {
          const now = g.now || {}
          setGameNotice(`游戏更新过了（清单 ${now.manifest || '?'}，包 ${now.bundles || '?'} 个）`
            + '。角色表和索引还是按旧包扫的，点右边「重新初始化」重扫一遍再改参数。')
        } else {
          setGameNotice('')
        }
        // 只要还在跑就继续轮询（哪怕 ready 已经是 true：那是重扫）
        if (st.running) {
          setTimeout(() => { initPoll() }, 2000)
          return
        }
        if (st.ready) return
        // 没在跑就停下来等人点按钮，别自己开始扫
      }, [])

      useEffect(() => {
        initAlive.current = true
        initPoll()
        return () => { initAlive.current = false }
      }, [initPoll])

      // 准备好了才拉数据：以前先拉会导致 characters.json 还没生成就查角色，
      // 面板停在"没有布料组件"上。遮罩要一直盖到组件真的到手，否则
      // "索引好了但还在读组件"那十几秒又会露出一个空面板（实测）。
      const [bootLoading, setBootLoading] = useState(false)
      useEffect(() => {
        if (!initReady) return
        setBootLoading(true)
        refresh().catch(() => setBootLoading(false))
      }, [initReady])

      // 设置里点了「初始化」→ 广播事件（和清草稿一个套路，两个实例都收得到）
      const initRestartRef = useRef(null)
      useEffect(() => {
        const on = (e) => {
          const d = (e && e.detail) || {}
          setInitClosed(false)
          if (initRestartRef.current) initRestartRef.current(!!d.full)
        }
        window.addEventListener('cloth-studio:init', on)
        return () => window.removeEventListener('cloth-studio:init', on)
      }, [])

      const initRestartImpl = async (full) => {
        // 先本地置成"正在跑"：worker 单线程，前面排着慢调用时点下去十几秒没反应（实测）
        setInitClosed(false)
        setInitState((cur) => ({
          ...cur, pending: false, running: true, stage: 'start',
          done: 0, total: 0, elapsed: 0, lines: [], error: '',
        }))
        try {
          const r = await call({ action: 'initRun', full: !!full })
          if (r && r.ok) {
            setInitState((cur) => ({ ...cur, ...r, pending: false, running: true }))
            setTimeout(() => { initPoll() }, 600)
          } else {
            const why = (r && r.error) || '启动失败'
            setInitState((cur) => ({ ...cur, running: false, error: why, stage: 'blocked' }))
            // 初始化卡片可能在设置页里没展开：错误同时挂到面板顶部，别让它悄无声息
            setError(`初始化没跑起来：${why}`)
          }
        } catch (e) {
          setInitState((cur) => ({ ...cur, running: false, error: `启动失败：${e.message}` }))
        }
        initAlive.current = true
        initFails.current = 0
        setTimeout(() => { initPoll() }, 800)
      }
      initRestartRef.current = initRestartImpl
      const initRestart = initRestartImpl

      // 排查用：把 localStorage 里存着的未应用改动报给宿主（只在本页开一次）。
      // "值丢了"到底是没写进值表、还是写了又被冲掉，看这条日志就能分开。
      useEffect(() => {
        if (window.__CT_DUMPED__) return
        window.__CT_DUMPED__ = true
        try {
          const rows = []
          for (let i = 0; i < window.localStorage.length; i++) {
            const k = window.localStorage.key(i)
            if (!k || k.indexOf('cloth-studio.') !== 0) continue
            if (k.indexOf('cloth-studio.edits.') !== 0 && k.indexOf('cloth-studio.import.') !== 0) continue
            const v = window.localStorage.getItem(k) || ''
            let n = -1
            try { n = Object.keys(JSON.parse(v) || {}).length } catch { /* 不是对象 */ }
            rows.push({ key: k, bytes: v.length, comps: n, head: v.slice(0, 240) })
          }
          if (!rows.length) {
            call({ action: 'clientLog', lines: [{ lvl: 'info', ev: 'editsDump', d: '浏览器里没有存任何未应用改动' }] })
            return
          }
          call({
            action: 'clientLog',
            lines: rows.map((r) => ({ lvl: 'info', ev: 'editsDump', d: JSON.stringify(r) })),
          })
        } catch (e) {
          call({ action: 'clientLog', lines: [{ lvl: 'warn', ev: 'editsDump', d: `读取失败 ${e.message}` }] })
        }
      }, [])

      const [dataVer, setDataVer] = useState(0)

      const [compsLoading, setCompsLoading] = useState(false)

      const loadComps = useCallback(async (id) => {
        if (!id) return
        setBusy(true)
        setCompsLoading(true)
        let res
        try {
          res = await call({ action: 'components', char: id })
        } catch (error) {
          setError(`读取组件出错: ${error.message}`)
          setBusy(false)
          setCompsLoading(false)
          setBootLoading(false)
          return
        }
        setBusy(false)
        setCompsLoading(false)
        setBootLoading(false)
        if (!res || !res.ok) {
          setError((res && res.error) || '读取组件失败')
          return
        }
        const list = (res && res.components) || []
        if (!list.length) {
          // 后端能答 ok 但没有组件 = 索引里这个角色的段没解出来（磁盘满/包坏了/扫描没跑完）。
          // 以前这里什么都不说，预览就一直停在"准备中"，看着像插件卡死。
          setError(`${id} 在索引里没有可用组件：先确认磁盘有空间，再跑一次「完整扫描」。`)
          setComps([])
          return
        }
        setError('')
        const saved = readLabels()
        // 先亮起来：components 一到就立刻上屏，别等 fileValues 那一路
        setComps(res.components.map((c) => {
          const text = saved[`${id}|${c.suffix}`]
          return text ? { ...c, label: text } : c
        }))
        // 再要一份"文件里现在是什么值"。以前面板显示的是 出厂值+值表，
        // 表里没行就显示成出厂值，看着像"文件被还原了"
        let fv = {}
        try {
          const fr = await call({ action: 'fileValues', char: id })
          if (fr && fr.ok) fv = fr.values || {}
        } catch { /* 读不到就退回旧口径 */ }
        setFileVals(fv)
        const next = {}
        for (const c of res.components) next[c.name] = { ...paramsOf(c), ...(fv[c.name] || {}) }
        // 上次没应用的改动带回来（只带差异，文件里的值永远以文件为准）
      // 注意：float32 折过的值（0.4 → 0.4000000059604645）必须按容差清掉，
      // 否则"未写入"角标会跟着 localStorage 一起活到下次打开。
        try {
          const raw = window.localStorage.getItem(editsKey(id))
          if (raw) {
            const map = JSON.parse(raw) || {}
            let n = 0
            const numSame = (a, b) => {
              if (typeof a !== 'number' || typeof b !== 'number') return a === b
              const d = Math.abs(a - b)
              return d <= 1e-6 || d <= Math.abs(b) * 1e-5
            }
            for (const name of Object.keys(map)) {
              const comp = res.components.find((x) => x.name === name)
              if (!comp || !map[name] || !Object.keys(map[name]).length) continue
              const file = next[comp.name] || {}
              const clean = {}
              for (const [k, v] of Object.entries(map[name])) {
                // 和文件里是同一个数（float32 折过）就不算"改动"
                if (numSame(v, file[k])) continue
                clean[k] = v
              }
              if (!Object.keys(clean).length) continue
              next[comp.name] = { ...(next[comp.name] || {}), ...clean }
              n++
            }
            if (n) setNote(`带回了 ${n} 个组件没应用的改动`)
          }
        } catch { /* 坏数据就当没有 */ }
        // 服务端草稿：换浏览器 / 清了缓存也还在（localStorage 只管这台机器）
        let wiped = false
        try {
          const d = await call({ action: 'draftLoad', char: id })
          // 服务端草稿被"清空"过：本地存的也必须一起丢，否则下次打开又塞回来
          if (d && d.ok && d.wipe) draftWipeRef.current = d.wipe
          if (d && d.ok && d.wipe && window.localStorage.getItem('cloth-studio.draftWipe') !== d.wipe) {
            wiped = true
            try {
              window.localStorage.removeItem(`cloth-studio.edits.${id}`)
              window.localStorage.removeItem(`cloth-studio.curves.${id}`)
              // 导入待装的角色也在本地：一并清掉，否则"清空草稿"之后
              // 「安装全部」还挂着上次导入的几十个角色
              const kill = []
              for (let i = 0; i < window.localStorage.length; i++) {
                const k = window.localStorage.key(i)
                if (k && k.indexOf('cloth-studio.import.') === 0) kill.push(k)
              }
              for (const k of kill) window.localStorage.removeItem(k)
              window.localStorage.setItem('cloth-studio.draftWipe', d.wipe)
            } catch { /* 清不掉就让下面的数值比较兜着 */ }
            next = {}
            setCurveEdits({})
            setPendingAll([])   // 直接清掉列表，不等下一次扫描
            refreshPending()
          }
          // 刚被清空过：服务端那份草稿也作废，别再读回来（否则清了又塞回来）
          if (!wiped && d && d.ok && d.edits) {
            let n = 0
            for (const name of Object.keys(d.edits)) {
              const comp = res.components.find((x) => x.name === name)
              const fields = d.edits[name]
              if (!comp || !fields || !Object.keys(fields).length) continue
              next[comp.name] = { ...(next[comp.name] || {}), ...fields }
              n++
            }
            if (n) setNote(`带回了 ${n} 个组件没应用的改动（服务端草稿）`)
          }
        } catch { /* 草稿读不到不影响用 */ }
        setEdits(next)
        // 清空草稿之后这里要再扫一遍：上面 wipe 分支可能先被别的 refresh()
        // 的异步回调覆盖回旧列表（实测会短暂显示"安装全部（1）"）
        if (wiped) refreshPending()
        const names = res.components.map((c) => c.name)
        setTargets(names)
        const prefer = res.components.find((c) => c.suffix === 'XX') || res.components[0]
        setActive(prefer ? prefer.name : '')
      }, [])

      // 还原/安装之后，参数面板必须跟着变成文件里的真实值，
      // 否则界面还显示旧数字，"和原版一致"与面板自相矛盾。
      // takeFile: 这次操作"真的改了文件"的组件名；只有它们按文件刷新，
      // 其它的保留面板里没应用的改动 —— 以前是整表覆盖，于是"改了一半没应用，
      // 点个应用/安装就把改动冲回默认"。
      // 把"面板现在的值"打包成一个角色块（params 已经合并过 edits）
      // curveMap: 组件名 -> 曲线数组（已经和面板上的曲线改动合并过）
      // baseMap = 这个角色"文件里现在装着的值"。导出必须以它为准：
      // components 里的 params 是面板值（被 clamp 过的 springPower/particleLimit…），
      // 拿它当底导出，再导入就会把这些 clamp 值当成"用户的改动"，
      // 于是 3 个角色导出去、导入却报 6 个待改（用户实测）。
      const buildBlock = (id, list, editMap, curveMap, baseMap) => ({
        char: id,
        components: (list || []).map((c) => {
          const base = (baseMap && baseMap[c.name]) || paramsOf(c)
          const block = {
            name: c.name,
            suffix: c.suffix || '',
            params: { ...base, ...((editMap || {})[c.name] || {}) },
          }
          const cv = curveMap && curveMap[c.name]
          if (cv && cv.length) block.curves = packCurves(cv)
          return block
        }),
      })

      const downloadJson = (name, obj) => {
        try {
          const text = JSON.stringify(obj, null, 2)
          const blob = new Blob([text], { type: 'application/json' })
          const url = URL.createObjectURL(blob)
          const a = document.createElement('a')
          a.href = url
          a.download = name
          document.body.appendChild(a)
          a.click()
          a.remove()
          setTimeout(() => URL.revokeObjectURL(url), 1500)
          setIoNote(`已导出 ${name}（${Math.round(text.length / 1024)} KB）`)
        } catch (e) {
          setIoNote(`导出失败：${e.message}`)
        }
      }

      // 取一个角色所有组件的曲线（含当前角色面板上还没写的曲线改动）
      const curvesForExport = useCallback(async (id, list) => {
        const out = {}
        let r = null
        try { r = await call({ action: 'curvesAll', char: id }) } catch { r = null }
        const byName = {}
        for (const x of ((r && r.ok && r.components) || [])) byName[x.name] = x.curves
        const draftAll = (id === charRef.current) ? (curveEditsRef.current || {}) : {}
        for (const c of (list || [])) {
          const list2 = byName[c.name]
          if (!list2 || !list2.length) continue
          out[c.name] = mergeCurveList(list2, draftAll[c.name])
        }
        return out
      }, [])

      const exportCurrent = async () => {
        if (!char) { setIoNote('先选一个角色'); return }
        setIoNote(`导出 ${char}…`)
        try {
          const cv = await curvesForExport(char, comps)
          downloadJson(`cloth-${char}.json`, packExport([buildBlock(char, comps, editsRef.current, cv, fileVals)]))
          setIoNote(`已导出 ${char}（含曲线）`)
        } catch (e) {
          setIoNote(`导出失败：${e.message}`)
        }
      }

      const exportAll = useCallback(async () => {
        if (!chars.length) { setIoNote('角色列表还没加载好'); return }
        const blocks = []
        for (let i = 0; i < chars.length; i++) {
          const id = chars[i]
          setIoNote(`导出中 ${i + 1}/${chars.length}：${id}`)
          if (id === char) {
            blocks.push(buildBlock(id, comps, editsRef.current, await curvesForExport(id, comps), fileVals))
            continue
          }
          try {
            const r = await call({ action: 'components', char: id })
            const fv = await call({ action: 'fileValues', char: id })
            if (r && r.ok) {
              blocks.push(buildBlock(id, r.components, null, await curvesForExport(id, r.components),
                (fv && fv.ok && fv.values) || null))
            }
          } catch { /* 单个角色读失败不该拖垮整次导出 */ }
        }
        downloadJson(`cloth-all-${blocks.length}.json`, packExport(blocks))
      }, [chars, char, comps, buildBlock, curvesForExport, fileVals])

      const curveEditsRef = React.useRef({})

      const importFile = useCallback(async (file) => {
        if (!file) return
        let payload
        try {
          payload = parseExport(await file.text())
        } catch (e) {
          setIoNote(`导入失败：${e.message}`)
          return
        }
        let hit = 0
        let stored = 0
        let curveHit = 0
        let skipped = 0
        // 先把上一次导入留下的待装条目清掉：那些角色可能已经装过了，
        // 留着会让「安装全部（N）」的 N 比实际该装的多（用户实测 3 个变 6 个）。
        try {
          const drop = []
          for (let i = 0; i < window.localStorage.length; i++) {
            const k = window.localStorage.key(i)
            if (k && k.indexOf('cloth-studio.import.') === 0) drop.push(k)
          }
          for (const k of drop) window.localStorage.removeItem(k)
        } catch { /* localStorage 不可用就算了 */ }
        importRunRef.current = true
        setImportResult(null)
        setImportJob({ i: 0, total: payload.chars.length, char: '' })
        setIoNote(`正在导入 ${payload.chars.length} 个角色…`)
        for (let bi = 0; bi < payload.chars.length; bi++) {
          const b = payload.chars[bi]
          setImportJob({ i: bi + 1, total: payload.chars.length, char: b.char })
          // 让浏览器把这帧画出来，否则 53 个角色跑完才看到进度（等于没有）
          await new Promise((r) => setTimeout(r, 0))
          const compsHere = compsRef.current || []
          const curChar = charRef.current || char
          if (b.char === curChar && compsHere.length) {
            const next = { ...editsRef.current }
            const curveNext = { ...(curveEditsRef.current || {}) }
            for (const c of b.components) {
              const comp = compsHere.find((x) => x.name === c.name)
                || compsHere.find((x) => c.suffix && x.suffix === c.suffix)
              if (!comp) continue
              const ed = diffEdits(paramsOf(comp), c.params)
              if (Object.keys(ed).length) {
                next[comp.name] = { ...(next[comp.name] || {}), ...ed }
                hit++
              }
              // 曲线：整条照收（哪些和文件一样，载入后由 curveDiff 自动剔）
              const cvList = parseCurves(c.curves)
              if (cvList.length) {
                const one = { ...(curveNext[comp.name] || {}) }
                for (const cv of cvList) {
                  const entry = { useCurve: cv.useCurve }
                  if (cv.value !== null) entry.value = cv.value
                  if (cv.keys.length) {
                    entry.keys = {}
                    cv.keys.forEach((k, i) => { entry.keys[i] = { t: k.t, v: k.v } })
                  }
                  one[cv.key] = entry
                }
                curveNext[comp.name] = one
                curveHit++
              }
            }
            setEdits(next)
            if (curveHit) setCurveEdits(curveNext)
          } else {
            // 别的角色：先拿文件里的值比一遍，全一样就不存 —— 否则导一个"全角色"包
            // 会让「安装全部」多出几十个空角色，白跑一遍写入流程。
            let keep = null
            let readOk = false   // 和 keep=null 不同：这里区分"读不到文件值"和"读到了、没差异"
            try {
              const fv = await call({ action: 'fileValues', char: b.char })
              const cvAll = await call({ action: 'curvesAll', char: b.char })
              if (fv && fv.ok && cvAll && cvAll.ok) {
                const vals = fv.values || {}
                const byName = {}
                for (const x of cvAll.components || []) byName[x.name] = x.curves || []
                const comps2 = []
                for (const c of b.components) {
                  const f = vals[c.name] || {}
                  const out = { name: c.name, suffix: c.suffix || '', params: {} }
                  for (const [k, v] of Object.entries(c.params || {})) {
                    if (!numEq(v, f[k])) out.params[k] = v
                  }
                  const cur = []
                  for (const x of parseCurves(c.curves)) {
                    const o = (byName[c.name] || []).find((y) => y.key === x.key)
                    if (!o) continue
                    if (!sameCurveAs(x, o)) cur.push(x)
                  }
                  if (cur.length) out.curves = cur
                  if (Object.keys(out.params).length || cur.length) comps2.push(out)
                }
                readOk = true
                keep = comps2.length ? { char: b.char, components: comps2 } : null
              }
            } catch { keep = null }
            if (!readOk) {
              // 读不到文件值（后端抽风）：照旧整块存着，宁可多存也别丢用户的包
              try { window.localStorage.setItem(importKey(b.char), JSON.stringify(b)) } catch { /* 满了就算了 */ }
              stored++
            } else if (keep) {
              try { window.localStorage.setItem(importKey(b.char), JSON.stringify(keep)) } catch { /* 满了就算了 */ }
              stored++
            } else {
              skipped++
            }
          }
        }
        importRunRef.current = false
        setImportJob(null)
        refreshPending()
        setImportResult({ chars: payload.chars.length, hit, curveHit, stored, skipped })
        setIoNote(`导入完成：${payload.chars.length} 个角色`
          + `（当前角色 ${hit} 个组件有参数改动${curveHit ? `、${curveHit} 个带曲线` : ''}`
          + `${stored ? `，${stored} 个角色留着待装` : ''}`
          + `${skipped ? `，${skipped} 个和文件一样已跳过` : ''}）`)
      }, [char])

      // 当前角色"真的改过"的组件（和文件值比），用来决定「安装全部」能不能点
      const changedNow = (targets || []).filter((n) => {
        const cur = (edits && edits[n]) || {}
        const base = ((comps || []).find((c) => c.name === n) || {}).params || {}
        for (const [k, v] of Object.entries(cur)) {
          const b = base[k]
          if (typeof v === 'number' && typeof b === 'number') {
            if (Math.abs(v - b) > 1e-6) return true
          } else if (JSON.stringify(v) !== JSON.stringify(b)) {
            return true
          }
        }
        return false
      })
      // 除当前角色外，还有多少角色"导入了但没装"
      const pendingOthers = (pendingAll || []).filter((id) => id !== char)
      // changedNow 是"当前角色改过的组件名"（块），pendingOthers 是"别的角色"——
      // 单位不一样，以前直接相加，改一个角色的两个块就显示成"安装全部（2）"，
      // 看着像别的角色也被弄脏了（实测被当成脏数据报障）。角色数要按角色算。
      const installAllN = (changedNow.length ? 1 : 0) + pendingOthers.length
      const installAllParts = `当前角色 ${changedNow.length} 个组件 + ${pendingOthers.length} 个导入角色`
      const installAllWhy = importJob
        ? `导入还没跑完（${importJob.i}/${importJob.total}），等它完成再装`
        : gameRunning
        ? '日服客户端正在运行，先完全退出'
        : (!installAllN ? '没有待安装的改动（当前角色没改，也没有导入待装的角色）' : '')

      const installAll = useCallback(async () => {
        // 一次只跑一批：重复点会把同一个角色并发写两遍，包会坏
        if (installRunRef.current) return
        installRunRef.current = true
        setConfirmAll(false)
        setBusy(true)
        setNote('')
        setError('')
        const ids = []
        if (changedNow.length) ids.push(char)
        for (const id of pendingOthers) if (id && !ids.includes(id)) ids.push(id)
        const done = []
        const failed = []
        const reasons = {}
        const viaCount = { grow: 0, fit: 0 }
        let sacra = 0
        let streak = 0
        let lastErr = ''
        try {
          for (let i = 0; i < ids.length; i++) {
            const id = ids[i]
            setInstallJob({ i: i + 1, total: ids.length, char: id })
            setNote(`安装中 ${i + 1}/${ids.length}：${id}`)
            let groups = {}
            if (id === char) {
              // 当前角色：发完整参数（后端整条替换，只发差异会冲掉同组其它字段）
              const curNames = new Set(changedNow)
              for (const n of Object.keys(curveEditsRef.current || {})) {
                if (Object.keys(curveOps(n)).length) curNames.add(n)
              }
              for (const n of curNames) {
                const ops = curveOps(n)
                groups[n] = { ...(editsRef.current[n] || {}), ...ops }
              }
            } else {
              let raw = null
              try { raw = window.localStorage.getItem(importKey(id)) } catch { /* ignore */ }
              // 面板里改过没应用的（重开面板也还在的）也要装
              let pend = null
              try { pend = JSON.parse(window.localStorage.getItem(editsKey(id)) || 'null') } catch { /* ignore */ }
              if (!raw && !pend) continue
              let block = null
              if (raw) {
                try { block = JSON.parse(raw) } catch { failed.push(id); continue }
              }
              // 先读这个角色文件里现在的值，只装真的不一样的组件：
              // 值没变的角色不该被重写一遍（重写还会顺带扩容，白白动包）
              let fileComps = []
              try {
                const cr = await call({ action: 'components', char: id })
                if (cr && cr.ok) fileComps = cr.components || []
              } catch { /* 读不到就当全都要装 */ }
              for (const c of block.components || []) {
                if (!c || !c.name) continue
                const fc = fileComps.find((x) => x.name === c.name)
                  || fileComps.find((x) => c.suffix && x.suffix === c.suffix)
                if (fc) {
                  const diff = diffEdits(paramsOf(fc), c.params)
                  if (!Object.keys(diff).length) continue
                  groups[fc.name] = { ...paramsOf(fc), ...(c.params || {}) }
                } else {
                  groups[c.name] = c.params || {}
                }
              }
              // 导入文件里带的曲线：以前这条分支完全不管，实测 3 个角色
              // 的参数装上了、曲线一条没写（angleLimit 开关还是 0）
              for (const cc of (block && block.components) || []) {
                if (!cc || !cc.name) continue
                const ops = curveOpsOfList(cc.curves)
                if (!Object.keys(ops).length) continue
                const fc = fileComps.find((x) => x.name === cc.name)
                  || fileComps.find((x) => cc.suffix && x.suffix === cc.suffix)
                if (!fc) continue
                groups[fc.name] = { ...(groups[fc.name] || paramsOf(fc)), ...ops }
              }
              if (pend) {
                for (const name of Object.keys(pend)) {
                  const diff = pend[name]
                  if (!diff || !Object.keys(diff).length) continue
                  const fc = fileComps.find((x) => x.name === name)
                  if (!fc) continue
                  const merged = { ...paramsOf(fc), ...diff }
                  if (!Object.keys(diffEdits(paramsOf(fc), merged)).length) continue
                  groups[fc.name] = merged
                }
              }
            }
            if (!Object.keys(groups).length) {
              // 值都跟文件一样：不用装，直接当成完成，别让用户以为漏了
              done.push(id)
              if (id !== char) {
                try {
                  window.localStorage.removeItem(importKey(id))
                  window.localStorage.removeItem(editsKey(id))
                } catch { /* ignore */ }
              }
              continue
            }
            // 批量一律走智能适配：先试扩容（不牺牲任何组件），扩不出来才退回
            // "牺牲非胸部组件换空间"。普通安装留给手动单点。
            let res = null
            let via = 'grow'
            try {
              res = await call({
                action: 'applyGrow', char: id, targets: Object.keys(groups), groups, install: true,
              })
              if (!res || !res.ok) {
                const firstErr = (res && res.error) || ''
                // 后端本身不通（超时/队列满/worker 重启）时别再补一刀：
                // 那只会让整批多等一倍时间，直接按失败记
                const transport = /超时|队列已满|重启|worker|接口返回异常|请求失败/i.test(firstErr)
                if (!transport) {
                  res = await call({
                    action: 'applyFit', char: id, targets: Object.keys(groups), groups, install: true,
                  })
                  via = 'fit'
                  if (res && res.ok) {
                    res.growFallback = firstErr
                  } else if (res) {
                    res.error = `扩容失败：${firstErr}；退回牺牲也失败：${res.error || ''}`
                  }
                }
              }
            } catch (e) {
              // 单条请求挂了（超时 / 队列满 / worker 重启）不能把整批打断，
              // 但连续挂三次说明后端真的不行了，再等下去就是 65×180 秒的空转
              failed.push(id)
              reasons['请求失败'] = (reasons['请求失败'] || 0) + 1
              streak += 1
              lastErr = String((e && e.message) || e)
              if (streak >= 3) {
                setError(`连续 ${streak} 个失败（${lastErr}），已停止后面的安装，成功 ${done.length} 个`)
                break
              }
              continue
            }
            if (res && res.ok) {
              done.push(id)
              viaCount[via] = (viaCount[via] || 0) + 1
              if (Array.isArray(res.sacrificed)) sacra += res.sacrificed.length
              streak = 0
              if (id !== char) {
                try {
                  window.localStorage.removeItem(importKey(id))
                  window.localStorage.removeItem(editsKey(id))
                } catch { /* ignore */ }
              }
            } else {
              failed.push(id)
              {
                const msg = String((res && res.error) || '未知')
                const key = /压不进/.test(msg) ? '压不进'
                  : /没有匹配/.test(msg) ? '没有匹配到组件'
                    : /游戏|运行/.test(msg) ? '游戏开着'
                      : /磁盘|空间/.test(msg) ? '磁盘不足'
                        : /内存/.test(msg) ? '内存不足'
                          : '其它'
                reasons[key] = (reasons[key] || 0) + 1
              }
              // 区分"这一条装不进去"（压不进/没匹配到，继续下一条）和
              // "后端本身不行了"（超时/队列满/worker 重启），后者连续几次就别再空转
              const msg = String((res && res.error) || '未知')
              const fatal = /超时|队列已满|重启|worker|接口返回异常|请求失败/i.test(msg)
              if (fatal) {
                streak += 1
                lastErr = msg
                if (streak >= 3) {
                  setError(`连续 ${streak} 个请求没成功（${lastErr}），已停止后面的安装，成功 ${done.length} 个`)
                  break
                }
              } else {
                streak = 0
              }
              if (res && res.game_running) setGameRunning(true)
            }
          }
          refreshPending()
          // 批量装完，当前角色的"文件现值"也可能变了 → 重新读，别让角标一直显示"未写入"
          // 曲线那一侧也要重读，否则开关/帧改完面板还标着"未写入"
          if (char) { await refreshFileVals(char); setCurveVer((n) => n + 1) }
          if (char) await syncEdits(char, done.includes(char) ? Object.keys(editsRef.current || {}) : null)
          refresh(char)
          const why = Object.entries(reasons)
            .sort((a, b) => b[1] - a[1])
            .map(([k, v]) => `${k} ${v}`)
            .join('、')
          const viaText = [
            viaCount.grow ? `扩容装成 ${viaCount.grow}` : '',
            viaCount.fit ? `牺牲适配 ${viaCount.fit}${sacra ? `（改了 ${sacra} 处非胸部值）` : ''}` : '',
          ].filter(Boolean).join('、')
          setNote(`安装全部完成：成功 ${done.length} 个角色${viaText ? `（${viaText}）` : ''}`
            + (failed.length ? `，失败 ${failed.length} 个${why ? `（${why}）` : ''}` : ''))
        } catch (e) {
          setError(`安装全部出错：${e.message}`)
        } finally {
          installRunRef.current = false
          setInstallJob(null)
          setBusy(false)
        }
      }, [changedNow, pendingOthers, char, refresh, refreshPending])

      const syncEdits = useCallback(async (id, takeFile) => {
        if (!id) return
        let res
        try { res = await call({ action: 'components', char: id }) } catch { return }
        if (!res || !res.ok) return
        const saved = readLabels()
        // 组件表里的 params 可能来自值表（表里还留着上次装过的数），
        // 只有 fileValues 才是"文件里现在装着的值"。还原原始文件之后两者会分叉：
        // 拿表值当基准，面板就会把原版值全判成"未写入"（实测踩过）。
        let fv = {}
        try {
          const fr = await call({ action: 'fileValues', char: id })
          if (fr && fr.ok) fv = fr.values || {}
        } catch { /* 读不到就退回组件表 */ }
        // 这份 fv 必须发布出去：面板的"文件"列、未写入计数都用 fileVals 状态，
        // 只在这里用局部 fv 的话，两边会拿着不同时间的读数比，
        // 明明装好了也会显示"面板 ≠ 文件"（实测：装完 HD/XZ 全被标未写入）
        if (Object.keys(fv || {}).length) setFileVals(fv)
        const fileOf = (c) => ({ ...paramsOf(c), ...((fv || {})[c.name] || {}) })
        const prevBase = {}
        for (const c of compsRef.current || []) prevBase[c.name] = fileOf(c)
        const curEdits = editsRef.current || {}
        const takeAll = !takeFile
        const take = new Set(takeFile || [])
        const keysDiffer = (a, b) => {
          if (!a || !b) return false
          for (const k of Object.keys(a)) {
            const x = a[k]; const y = b[k]
            if (typeof x === 'number' && typeof y === 'number') { if (Math.abs(x - y) > 1e-6) return true }
            else if (JSON.stringify(x) !== JSON.stringify(y)) return true
          }
          return false
        }
        const kept = []
        const next = {}
        for (const c of res.components) {
          const file = fileOf(c)
          const mine = curEdits[c.name]
          const unsaved = mine && prevBase[c.name] && keysDiffer(mine, prevBase[c.name])
          if (unsaved && !takeAll && !take.has(c.name)) { next[c.name] = mine; kept.push(c.suffix) }
          else next[c.name] = file
        }
        if (kept.length) {
          setUndoSnap({ edits: curEdits, active, note: `保留了 ${kept.length} 个组件没应用的改动：${kept.join('、')}` })
          setNote(`保留了 ${kept.length} 个组件没应用的改动：${kept.join('、')}`)
        }
        setComps(res.components.map((c) => {
          const text = saved[`${id}|${c.suffix}`]
          return text ? { ...c, label: text } : c
        }))
        setEdits(next)
        setTargets((cur) => {
          const alive = cur.filter((n) => res.components.some((c) => c.name === n))
          return alive.length ? alive : res.components.map((c) => c.name)
        })
        setActive((cur) => res.components.some((c) => c.name === cur)
          ? cur
          : ((res.components.find((c) => c.suffix === 'XX') || res.components[0] || {}).name || ''))
        // 导入过的角色：切过来自动把改动带进面板
        try {
          const raw = window.localStorage.getItem(importKey(id))
          if (raw) {
            const b = JSON.parse(raw)
            const merged = { ...next }
            const curveNext = { ...(curveEditsRef.current || {}) }
            let n = 0
            let cn = 0
            for (const c of (b.components || [])) {
              const comp = res.components.find((x) => x.name === c.name)
                || res.components.find((x) => c.suffix && x.suffix === c.suffix)
              if (!comp) continue
              const ed = diffEdits(paramsOf(comp), c.params)
              if (Object.keys(ed).length) {
                merged[comp.name] = { ...(merged[comp.name] || {}), ...ed }
                n++
              }
              // 导入文件里带的曲线，也要在这个角色身上生效
              const cvList = parseCurves(c.curves)
              if (cvList.length) {
                const one = { ...(curveNext[comp.name] || {}) }
                for (const cv of cvList) {
                  const entry = { useCurve: cv.useCurve }
                  if (cv.value !== null) entry.value = cv.value
                  if (cv.keys.length) {
                    entry.keys = {}
                    cv.keys.forEach((k, i) => { entry.keys[i] = { t: k.t, v: k.v } })
                  }
                  one[cv.key] = entry
                }
                curveNext[comp.name] = one
                cn++
              }
            }
            if (cn) setCurveEdits(curveNext)
            if (n || cn) {
              setEdits(merged)
              window.localStorage.removeItem(importKey(id))
              setIoNote(`已带出导入的改动：${n} 个组件`
                + (cn ? ` + ${cn} 个组件的曲线` : '') + '（还没应用）')
            }
          }
        } catch { /* 坏数据就当没导入过 */ }
        // 分档建议是照着旧数值算的，值一变就作废，免得点了套用拿到过期向量
        setTiers(null)
        // 文件内容变了，哪怕面板值一样也要重算余量
        budgetSig.current = ''
      }, [])

      useEffect(() => {
        // 索引还没就绪时读组件毫无意义：还会占住单线程 worker 十几秒，
        // 把向导的 configGet 堵在后面（实测：表单空白 15 秒）
        if (initReady && char) loadComps(char)
      }, [char, dataVer, initReady])

      // 曲线上的改动跟着角色存本地：换组件/重开面板都别丢
      useEffect(() => {
        if (!char) return
        if (curveLoadedFor.current === char) return
        curveLoadedFor.current = char
        try {
          const raw = window.localStorage.getItem(`cloth-studio.curves.${char}`)
          setCurveEdits(raw ? (JSON.parse(raw) || {}) : {})
        } catch { setCurveEdits({}) }
      }, [char])

      useEffect(() => {
        if (!char) return
        try {
          window.localStorage.setItem(`cloth-studio.curves.${char}`, JSON.stringify(curveEdits))
        } catch { /* 存不下就算了 */ }
      }, [char, curveEdits])

      // 排查用：把浏览器的曲线草稿整份报给宿主一次（只在本页开一次）。
      // "未写入"到底是真差异还是浮点/结构误判，看 physics/curve_drafts.json 就能分清。
      useEffect(() => {
        if (!initReady || !char || window.__CT_CURVE_DUMPED__) return
        window.__CT_CURVE_DUMPED__ = true
        try {
          const all = {}
          for (let i = 0; i < window.localStorage.length; i++) {
            const k = window.localStorage.key(i)
            if (!k || k.indexOf('cloth-studio.curves.') !== 0) continue
            const id = k.slice('cloth-studio.curves.'.length)
            try { all[id] = JSON.parse(window.localStorage.getItem(k) || '{}') } catch { all[id] = { broken: true } }
          }
          call({ action: 'curveDump', drafts: all })
        } catch { /* 排查代码，失败就算了 */ }
      }, [char, initReady])

      // 曲线：跟着当前组件走（读现包，能改）
      useEffect(() => {
        if (!char || !active) { setCurveData(null); return }
        let alive = true
        call({ action: 'curves', char, target: active }).then((r) => {
          if (alive && r && r.ok) setCurveData(r)
        })
        return () => { alive = false }
      }, [char, active, curveVer])

      // 文件值一刷新，曲线也要跟着重读：装完/还原/按文件重载之后，
      // 面板手里的曲线还是旧的那份，拿它比就会一直显示"已改"（实测）。
      useEffect(() => { setCurveVer((n) => n + 1) }, [fileVals])

      // 显式重读一次曲线（装完之后必须走这条，别指望 effect 的时序）。
      // 装完立刻读有可能拿到装之前那份（worker 刚写完、或者响应先到），
      // 于是"已改/未写入"全挂住；重读一次就对了 —— 这是实测出来的。
      const reloadCurves = async (name) => {
        const target = name || active || (compsRef.current[0] || {}).name
        if (!char || !target) return null
        try {
          const r = await call({ action: 'curves', char, target })
          if (r && r.ok) { setCurveData(r); return r }
        } catch { /* 读失败就保留旧的 */ }
        return null
      }

      // 曲线草稿里"和文件其实是同一个值"的残留要清掉（float32 折过的值也是），
      // 否则"已改 / N 处未写入"会跟着 localStorage 活到下次打开。
      // 单独成一个 effect：不依赖"草稿先载入还是曲线先回来"的时序。
      useEffect(() => {
        if (!curveData || !curveData.ok || !active) return
        setCurveEdits((cur) => {
          const forChar = (cur || {})[active] || {}
          const next = { ...forChar }
          let dropped = false
          for (const c of curveData.curves || []) {
            if (next[c.key] && !curveDiff(c, next[c.key])) { delete next[c.key]; dropped = true }
          }
          if (!dropped) return cur
          return { ...cur, [active]: next }
        })
      }, [curveData, active])

      // 曲线"算不算改过"的**唯一**判定。返回真正不同的字段；null = 和文件一致。
      // 以前"已改"只看草稿里有没有 keys —— 哪怕值和文件一模一样也一直标着，
      // 加上 float32 折尾，就变成永远消不掉的"未写入"。
      function curveDiff(c, e) {
        if (!c || !e) return null
        const out = {}
        if (e.useCurve !== undefined && (e.useCurve ? 1 : 0) !== (c.useCurve ? 1 : 0)) out.useCurve = e.useCurve
        if (e.value !== undefined && !numEq(e.value, c.value)) out.value = e.value
        const keys = {}
        for (const [i, kv] of Object.entries(e.keys || {})) {
          const k = (c.keys || [])[Number(i)] || {}
          const one = {}
          if (kv.t !== undefined && !numEq(kv.t, k.t)) one.t = kv.t
          if (kv.v !== undefined && !numEq(kv.v, k.v)) one.v = kv.v
          if (Object.keys(one).length) keys[i] = one
        }
        if (Object.keys(keys).length) out.keys = keys
        return Object.keys(out).length ? out : null
      }

      // 诊断：曲线角标挂着时，把"草稿 vs 文件"原样打进 worker 日志（排查用，1.5 秒防抖）
      useEffect(() => {
        if (!char || !active) return undefined
        const list = curveDirtyList()
        if (!list.length) return undefined
        const t = setTimeout(() => {
          try {
            call({
              action: 'clientLog',
              lines: [{
                lvl: 'warn',
                ev: 'curvePending',
                d: JSON.stringify({
                  char, active, list,
                  draft: ((curveEdits || {})[active] || {}),
                  file: ((curveData || {}).curves || []).map((c) => ({
                    k: c.key, u: c.useCurve, v: c.value,
                    keys: (c.keys || []).map((k) => [k.t, k.v]),
                  })),
                  params: diffEdits({ ...paramsOf(comps.find((c) => c.name === active) || {}), ...((fileVals || {})[active] || {}) }, edits[active] || {}),
                }),
              }],
            }).catch(() => {})
          } catch { /* ignore */ }
        }, 1500)
        return () => clearTimeout(t)
      }, [char, active, curveEdits, curveData, edits])

      // 记住上次选的角色；表变了就丢掉失效的那个
      useEffect(() => {
        if (!char) return
        try { window.localStorage.setItem('cloth-studio.char', char) } catch {}
      }, [char])

      useEffect(() => {
        if (!chars.length) return
        if (char && chars.includes(char)) return
        const saved = (() => {
          try { return window.localStorage.getItem('cloth-studio.char') } catch { return '' }
        })()
        if (saved && chars.includes(saved)) setChar(saved)
        else if (!char) setChar(chars[0])
      }, [chars])

      useEffect(() => {
        // 索引没就绪时这个 state 会冷扫 15 秒，把向导的 configGet 堵死（实测两次）
        if (!initReady || !char) return
        let alive = true
        call({ action: 'state', char }).then((s) => { if (alive && s.ok && s.char) setStatus(s) })
        return () => { alive = false }
      }, [char, initReady])

      // 没应用的改动落盘：重载插件、关掉面板再打开都能原样带回来
      useEffect(() => {
        if (!char || !comps.length) return
        // comps 还是上一个角色的（切角色后要等 loadComps 回来）：这时写会把 A 的
        // 改动塞进 B 的键，B 一打开就带出 A 的数，而 A 自己的记录被删掉
        if (comps[0].char && comps[0].char !== char) return
        const saved = {}
        for (const c of comps) {
          const e = edits[c.name]
          if (!e) continue
          // 基准 = 面板上"文件里现在装着的值"（paramsOf 只是兜底）。
          // 拿组件表值当基准会把"已经写进文件的值"判成未写入，草稿就永远清不掉。
          const base = { ...paramsOf(c), ...((fileVals || {})[c.name] || {}) }
          const d = diffEdits(base, e)
          if (Object.keys(d).length) saved[c.name] = d
        }
        try {
          if (Object.keys(saved).length) window.localStorage.setItem(editsKey(char), JSON.stringify(saved))
          else window.localStorage.removeItem(editsKey(char))
        } catch { /* 存不下就算了 */ }
      }, [char, comps, edits, fileVals])

      // 未写入文件的改动：本地 + 服务端各存一份。只存差异，空了自己撤掉。
      useEffect(() => {
        if (!char || !comps.length) return undefined
        if (comps[0].char && comps[0].char !== char) return undefined
        const diff = {}
        for (const c of comps) {
          const e = edits[c.name]
          if (!e) continue
          const base = { ...paramsOf(c), ...((fileVals || {})[c.name] || {}) }
          const d = diffEdits(base, e)
          if (Object.keys(d).length) diff[c.name] = d
        }
        const timer = setTimeout(() => {
          call({ action: 'draftSave', char, edits: diff, wipe: draftWipeRef.current }).then((r) => {
            // 保存失败一定要说出来：以前这里只处理 stale，后端 NameError 被吞掉，
            // 面板显示"已保存"，其实改的值一个都没落盘（实测踩过）。
            if (r && r.ok === false) {
              setNote(`草稿保存失败：${r.error || '未知原因'} —— 这些改动只在浏览器里，刷新/重启就没了`)
              return
            }
            if (!r || !r.stale) return
            // 草稿在我们读完之后被清空过：这份数据已经作废，本地也一起丢
            draftWipeRef.current = r.wipe
            setEdits({})
            setCurveEdits({})
            setPendingAll([])
            try {
              window.localStorage.removeItem(editsKey(char))
              window.localStorage.removeItem(`cloth-studio.curves.${char}`)
              const kill = []
              for (let i = 0; i < window.localStorage.length; i++) {
                const k = window.localStorage.key(i)
                if (k && k.indexOf('cloth-studio.import.') === 0) kill.push(k)
              }
              for (const k of kill) window.localStorage.removeItem(k)
              window.localStorage.setItem('cloth-studio.draftWipe', r.wipe)
            } catch { /* ignore */ }
            setNote('草稿已被清空，面板里的旧值已丢弃')
          }).catch(() => {})
        }, 1200)
        return () => clearTimeout(timer)
      }, [char, comps, edits, fileVals])

      // 试算范围 = 勾选的组件 ∪ 面板上已经改过值的组件。
      // 只按勾选算会出现"我看着的是 XX、勾的是 ED"，于是 ED 没变化 →
      // 后端回"无改动"，看着就像改值没反应（实测踩过）。
      const budgetTargets = React.useMemo(() => {
        const out = new Set(targets)
        for (const c of comps) {
          const a = edits[c.name]
          if (!a) continue
          const b = c.params || {}
          for (const k of Object.keys(a)) {
            const va = a[k]
            const vb = b[k]
            if (typeof va === 'number' && typeof vb === 'number') {
              if (Math.abs(va - vb) > 1e-6) { out.add(c.name); break }
            } else if (JSON.stringify(va) !== JSON.stringify(vb)) { out.add(c.name); break }
          }
        }
        return [...out]
      }, [targets, edits, comps])

      useEffect(() => {
        if (!char) return undefined
        const ticket = ++budgetSeq.current
        if (!comps.length || !budgetTargets.length) {
          setBudgetBusy(false)
          setBudget(null)
          return undefined
        }
        // 不做"有请求在飞就跳过"的节流：worker 那边本来就串行，
        // 而跳过逻辑一旦卡在 in-flight 上（比如某次请求没回来）就会永久不再重算，
        // 表现正是"值改了、余量却一直显示无改动"。只用 ticket 丢掉过期结果。
        const run = async () => {
          // 同样的输入算过了就不再算：某些渲染会让 edits/targets 换新对象但内容不变，
          // 那样 effect 会自激成"无限重算"。
          const sig = JSON.stringify({ char, targets: [...budgetTargets].sort(), g: edits })
          if (sig === budgetSig.current && budgetRef.current) {
            setBudgetBusy(false)
            return
          }
          budgetSig.current = sig
          setBudget(null)   // 旧结论立刻作废：宁可显示"计算中"，也不显示过期的"无改动"
          budgetPending.current += 1
          setBudgetBusy(true)
          try {
            const res = await call({ action: 'budget', char, targets: budgetTargets, groups: withCurveOps(edits) })
            if (budgetSeq.current === ticket) { setBudget(res); budgetRef.current = res }
          } catch (e) {
            if (budgetSeq.current === ticket) setBudget({ ok: false, error: e.message })
          } finally {
            // busy 必须无条件清掉：以前按 ticket 清，结果新一次请求把 ticket 顶掉后
            // 老的这次永远不清，界面就一直卡在"重算中…"
            budgetPending.current -= 1
            if (budgetPending.current <= 0) {
              budgetPending.current = 0
              setBudgetBusy(false)
            }
          }
        }
        const timer = setTimeout(run, 200)
        return () => clearTimeout(timer)
      }, [char, budgetTargets, edits, budgetTick])

      compsRef.current = comps
      editsRef.current = edits
      curveEditsRef.current = curveEdits
      const current = comps.find((c) => c.name === active)
      const params = edits[active] || {}

      // 手感预测：参数/几何一变就向后端要一次（单一来源，不在前端重复一套公式）
      const [dyn, setDyn] = useState(null)
      const dynKey = JSON.stringify(params || {})
      useEffect(() => {
        if (!char || !active) { setDyn(null); return }
        let alive = true
        const timer = setTimeout(() => {
          call({ action: 'predict', char, block: active, params: edits[active] || {} })
            .then((r) => { if (alive && r && r.ok) setDyn(r.predict) })
            .catch(() => { /* 预测失败不影响别的 */ })
        }, 160)
        return () => { alive = false; clearTimeout(timer) }
      }, [char, active, dynKey])


      // 把一层分组的参数一次性还原成出厂值（只改面板，不写文件）
      const resetGroup = (group) => {
        if (!active) return
        const d = ((comps.find((c) => c.name === active) || {}).defaults) || {}
        const patch = {}
        for (const k of group.keys) {
          if (d[k] !== undefined) patch[k] = d[k]
        }
        if (!Object.keys(patch).length) {
          setNote('这一组的出厂值没读到，没法还原')
          return
        }
        setUndoSnap({ edits, active })
        setEdits((cur) => ({ ...cur, [active]: { ...(cur[active] || {}), ...patch } }))
        setNote(`「${group.title}」${Object.keys(patch).length} 项已还原成出厂值（还没写进文件）`)
      }

      // 丢掉面板里未应用的改动，按文件里的真实值重灌
      // 套用某一块的档位：只写进这一块的编辑区（不动别的勾选块）
      const applyPlan = (preset) => {
        if (!active || !preset) return
        setUndoSnap({ edits, active })
        setEdits((cur) => ({ ...cur, [active]: { ...(cur[active] || {}), ...preset } }))
        setTargets((cur) => (cur.includes(active) ? cur : [...cur, active]))
        setNote(`已套用档位到 ${active}（只改这一块），可继续微调`)
      }

      // 清干净"未写入"：面板值回到文件值 + 本地草稿 + 服务端草稿 + 待装导入
      // （以前只能从外部调 draftWipe，还开着的页面会把旧值又写回去）
      const discardDrafts = async () => {
        setBusy(true)
        try {
          const res = await call({ action: 'draftWipe' }).catch(() => null)
          const stamp = res && res.ok ? res.at : null
          if (stamp) draftWipeRef.current = stamp
          setEdits({})
          setCurveEdits({})
          setPendingAll([])
          try {
            window.localStorage.removeItem(editsKey(char))
            window.localStorage.removeItem(`cloth-studio.curves.${char}`)
            const kill = []
            for (let i = 0; i < window.localStorage.length; i++) {
              const k = window.localStorage.key(i)
              if (k && k.indexOf('cloth-studio.import.') === 0) kill.push(k)
            }
            for (const k of kill) window.localStorage.removeItem(k)
            if (stamp) window.localStorage.setItem('cloth-studio.draftWipe', stamp)
          } catch { /* ignore */ }
          sigDraftReset()
          await refreshFileVals(char)
          // 面板数值也要按文件重灌：只清 edits 的话，被清掉的那个组件
          // 不会重新灌值，整页滑条会显示成 0。
          await syncEdits(char, comps.map((c) => c.name))
          setCurveVer((n) => n + 1)
          broadcastWipe()
          setNote('已丢弃所有草稿（参数 / 曲线 / 导入待装），面板回到文件里的值')
        } catch (e) {
          setError(`丢弃草稿出错：${e.message}`)
        } finally {
          setBusy(false)
        }
      }

      const reloadFromFile = () => {
        if (!char) return
        if (!window.confirm('把面板全部恢复成文件里的值？没应用的改动会丢掉（可用「撤销上次覆盖」找回）。')) return
        setNote('正在按文件重新载入…')
        syncEdits(char)
      }

      // 别的实例清了草稿：这边也得跟着清，否则会把旧值又写回草稿
      useEffect(() => {
        const onWipe = () => {
          setEdits({})
          setCurveEdits({})
          setPendingAll([])
          try {
            window.localStorage.removeItem(editsKey(char))
            window.localStorage.removeItem(`cloth-studio.curves.${char}`)
          } catch { /* ignore */ }
          refreshFileVals(char)
          syncEdits(char)
          setCurveVer((n) => n + 1)
        }
        window.addEventListener(WIPE_EVENT, onWipe)
        return () => window.removeEventListener(WIPE_EVENT, onWipe)
      }, [char, refreshFileVals, syncEdits])

      useEffect(() => {
        setLabelDraft(current?.label || '')
      }, [active, comps.length])

      // 一选到组件就把值灌进编辑区，不然滑块先是空的。
      // edits 也要进依赖：点「丢弃草稿」会把 edits 清空，但 active/current 没变，
      // 老代码不会补回来，面板上所有滑条就落到 `params[key] ?? 0` —— 全是 0。
      // 优先用文件里的真值，没有再退回出厂值。
      useEffect(() => {
        if (!current || !current.params) return
        setEdits((cur) => {
          if (cur[active]) return cur
          const fv = (fileVals || {})[current.name] || {}
          const base = (typeof paramsOf === 'function' ? paramsOf(current) : {}) || {}
          return { ...cur, [active]: { ...base, ...fv } }
        })
      }, [active, current, edits, fileVals])

      const saveLabel = () => {
        if (!active || !current) return
        const text = labelDraft.trim()
        const key = `${char}|${current.suffix}`
        const map = readLabels()
        if (text) map[key] = text
        else delete map[key]
        writeLabels(map)
        setComps((cur) => cur.map((c) => c.suffix === current.suffix
          ? { ...c, label: text || c.label }
          : c))
      }

      const setParam = (key, value) => {
        setEdits((cur) => {
          const next = { ...cur, [active]: { ...(cur[active] || {}), [key]: value } }
          return next
        })
        // 面板改的是"正在看的那个"，而写入/试算只认打勾的那些。
        // 两者不一致时用户会以为改了却算不到（实测踩过：勾着 XX、改的是别的，
        // 后端收到的还是 XX 的旧值，于是显示"无改动"、写入后物理回原版）。
        setTargets((cur) => (active && !cur.includes(active) ? [...cur, active] : cur))
        // Tip 就是曲线末帧的 value：只改 Tip 不改草稿，曲线那块会一直显示旧值未写入
        const ck = CURVE_OF_TIP[key]
        if (ck) {
          const base = ((curveData && curveData.curves) || []).find((c) => c.key === ck)
          const nk = ((base && base.keys) || []).length
          if (nk) {
            setCurveEdits((cur) => {
              const comp = { ...((cur || {})[active] || {}) }
              const one = { ...(comp[ck] || {}) }
              const keys = { ...(one.keys || {}) }
              keys[nk - 1] = { ...(keys[nk - 1] || {}), v: Number(value) }
              one.keys = keys
              comp[ck] = one
              return { ...cur, [active]: comp }
            })
          }
        }
      }

      const toggleName = (name) => {
        if (!name) return
        setTargets((cur) => cur.includes(name) ? cur.filter((n) => n !== name) : [...cur, name])
      }

      const copyTo = (names) => {
        const source = edits[active]
        if (!source) return
        setEdits((cur) => {
          const next = { ...cur }
          for (const n of names) next[n] = { ...source }
          return next
        })
      }

      const sameSuffix = () => {
        if (!current) return
        copyTo(comps.filter((c) => c.suffix === current.suffix).map((c) => c.name))
      }

      const apply = async (install, smart) => {
        setBusy(true)
        setNote('')
        setError('')
        // 扩容要重切块、必要时要补扫索引，一次几十秒到两分钟；以前这段时间
        // 页面上什么字都没有，看着就像"卡在安装中"。给个明确的等待提示 + 计时。
        if (install) {
          const t0 = Date.now()
          setNote('正在生成并安装…（首次可能要 1~2 分钟，别关页面）')
          const tick = setInterval(() => {
            const sec = Math.round((Date.now() - t0) / 1000)
            // 超过 15 秒说明不是常规路径了（多半在补扫索引，历史上这条要 60~90 秒）。
            // 不加这句话的话，界面只有秒数在跳，用户会以为卡死。
            const extra = sec >= 15
              ? ' · 正在补扫包索引（这一步偶尔会花 1 分钟），别关页面'
              : ''
            setNote(`正在生成并安装… 已用 ${sec} 秒${extra}`)
          }, 1000)
          applyTimerRef.current = tick
        }
        // 只把"真的改过"的组件发过去。edits 初始化时灌的是当前值，
        // 全量发送会让后端把没动的组件也重渲染一遍（10s+ 全是白干的活）。
        // 注意作用域：下面 finally 之后的 refresh 还要用 changed，
        // 以前它声明在 try 里面，成功了反而抛 ReferenceError。
        const changed = {}
        let res = null
        try {
          for (const n of targets) {
            const cur = edits[n] || {}
            const base = (comps.find((c) => c.name === n) || {}).params || {}
            const diff = {}
            for (const [k, v] of Object.entries(cur)) {
              const b = base[k]
              if (typeof v === 'number' && typeof b === 'number') {
                if (Math.abs(v - b) > 1e-6) diff[k] = v
              } else if (JSON.stringify(v) !== JSON.stringify(b)) {
                diff[k] = v
              }
            }
            const cops = curveOps(n)
            // 只发"改过的组件"，但该组件发完整参数：后端是整条替换，
            // 只发差异会把同一组件里其它调好的字段冲掉。
            // 曲线操作和 *CurveTip 是同一个字段，必须走 withCurveOps 对齐：
            // 以前试算用对齐、安装发原始草稿，后写覆盖的顺序不一样，
            // 装完文件里的末帧和面板草稿对不上，角标就一直挂着"未写入"。
            if (Object.keys(diff).length || Object.keys(cops).length) {
              changed[n] = withCurveOps({ [n]: cur })[n]
            }
          }
          // 一个组件都没改：绝不能"按表重装"混过去。表里可能是出厂值，
          // 那样会把原版字节写回游戏，界面上还显示"和原版一致"，看起来像没生效。
          if (!Object.keys(changed).length) {
            setNote('参数没有变化，没有写入。改了参数或勾选组件后再点。')
            setBusy(false)
            return
          }
          if (!Object.keys(changed).length && !install) {
            setNote('没有改动，跳过。')
            setBusy(false)
            return
          }
          // 诊断：把这次真正发出去的载荷记下来（排查"装了但没落地"用）
          try {
            call({ action: 'clientLog', lines: [{ lvl: 'info', ev: 'applySent',
              d: JSON.stringify({ char, active, targets: Object.keys(changed), payload: changed[active] || null }) }] }).catch(() => {})
          } catch { /* ignore */ }
          // 智能应用：优先扩容（不牺牲任何组件）；扩容不可行时才退回牺牲版
          res = await call({ action: smart ? 'applyGrow' : 'apply', char, targets: Object.keys(changed).length ? Object.keys(changed) : targets, groups: changed, install })
          if (smart && !res.ok) {
            const first = res.error || ''
            res = await call({
              action: 'applyFit', char,
              targets: Object.keys(changed).length ? Object.keys(changed) : targets,
              groups: changed, install,
            })
            if (res.ok) {
              res.growFallback = first
            } else {
              // 两段错因都要显示，否则只能看到"压不进原长度"，看不出真正原因
              res.error = `扩容失败：${first}\n退回压缩也失败：${res.error || ''}`
            }
          }
          if (!res.ok) {
            setError(res.error || '应用失败')
            return
          }
          const fixes = (res.fixes || [])
          if (fixes.length) {
            setError(`已自动纠正 ${fixes.length} 处会导致失效的设置：${fixes.join('，')}`)
          }
          const sac = (res.sacrificed || [])
          const grew = res.grew
          const growNote = grew === undefined ? ''
            : grew > 0 ? `，扩容 ${grew} 字节（余量 ${res.spare}）`
            : `，无需扩容（余量 ${res.spare}）`
          const md5s = (res.outputs || []).map((o) => o.md5).filter(Boolean)
          const md5Text = md5s.length ? md5s.join(' / ') : (res.r_md5 || res.md5 || '未记录')
          const skipNote = (res.skipped && res.skipped.length)
            ? `\n该布型不支持 ${res.skipped.length} 个字段，已跳过：${res.skipped.slice(0, 2).join('；')}`
            : ''
          let previewText = ''
          if (res.installed && syncPreview) {
            try {
              const pv = await call({ action: 'prefabSync', char, install: true })
              previewText = pv.already
                ? '\n预览副本已是最新，跳过'
                : pv.ok
                  ? `\n预览副本已同步 ${pv.written || 0} 个组件（扩容 ${pv.grew || 0} 字节）`
                  : `\n预览副本同步失败：${(pv.error || '').slice(0, 120)}`
            } catch (e) {
              previewText = `\n预览副本同步出错：${e.message}`
            }
          }
          // 后端装完会做一致性自检：清单里的 size/CRC 和文件对不上、或者有包还是改动版，
          // 游戏启动时就会删包/卡读取。这些以前只写进日志，用户看不到——现在挂到提示里。
          const cons = res.consistency
          const consBad = cons && cons !== 'ok' && (Array.isArray(cons) ? cons.length : true)
          const staleN = typeof res.droppedStale === 'number'
            ? res.droppedStale : ((res.droppedStale || []).length)
          const staleNote = staleN
            ? `\n清单里已经没有 ${staleN} 个包，它们的补丁按旧偏移写的，进游戏不会生效`
            : ''
          const leftNote = res.stillPatchedCount
            ? `\n还有 ${res.stillPatchedCount} 个包没备份、仍是改动版：${(res.stillPatched || []).slice(0, 3).join('、')}`
            : ''
          setNote(`${res.growFallback ? `扩容失败已退回牺牲组件：${res.growFallback}\n` : ''}命中 ${res.hit} 个组件${growNote}。MD5 ${md5Text}${skipNote}${
            res.installed ? '（已安装）' : '（未安装）'}${
            sac.length ? `\n为腾空间改动了 ${sac.length} 处：${
              sac.map((x) => `${x.name} → ${x.to ? JSON.stringify(x.to).slice(0, 60) : ''}`).join('，')}` : ''}${staleNote}${leftNote}`)
          if (consBad) {
            setError(`装完自检有问题（游戏启动可能删包）：${
              (Array.isArray(cons) ? cons : [String(cons)]).slice(0, 3).join('；')}`)
          }
        } catch (error) {
          setError(`应用出错: ${error.message}`)
        } finally {
          if (applyTimerRef.current) {
            clearInterval(applyTimerRef.current)
            applyTimerRef.current = null
          }
          setBusy(false)
        }
        // 刷新文件现值 + 按文件重灌面板。
        // 装成功了就全量重灌：被后端 clamp 过的值、该布型不支持的字段
        // （_apply_params 会 skip）在文件里本来就不是你填的数，
        // 只重灌 changed 那几个的话，那些键会永远挂着"未写入"。
        await refreshFileVals(char)
        // 判据用"这次是不是要安装 + 请求成功"，别只看 res.installed：
        // 有些路径（等长 apply 转发到 grow、或者后端漏了 installed 字段）
        // 会返回 undefined，于是"清草稿 + 重灌"整段被跳过，角标就再也下不去。
        const didInstall = !!install && !!res && res.ok
        if (didInstall) {
          // 写进去的曲线从草稿里删掉，别让它继续算进"N 处未写入"
          setCurveEdits((cur) => {
            const next = { ...(cur || {}) }
            for (const n of Object.keys(changed)) delete next[n]
            return next
          })
          await syncEdits(char)
          // 曲线必须显式重读：装完再读一次，再补一次 400ms 后的重读兜住"响应先到"。
          // 不这么做的话，面板会拿装之前那份曲线判定，角标一直挂着（实测）。
          const rc = await reloadCurves(active)
          setTimeout(() => { reloadCurves(active) }, 400)
          // 对账：把发出去的曲线操作和包里现在的值比一遍，没落地的直接报出来，
          // 而不是留一个永远消不掉的角标让人猜
          try {
            const sentOps = Object.keys(changed[active] || {}).filter((k) => k.startsWith('@'))
            const bad = []
            for (const op of sentOps) {
              const m = op.match(/^@(.+)\.k(\d+)\.(t|v)$/) || op.match(/^@(.+)\.(useCurve|value)$/)
              if (!m) continue
              const cv = (((rc || {}).curves) || []).find((c) => c.key === m[1])
              if (!cv) continue
              const want = (changed[active] || {})[op]
              const got = m[3] === undefined
                ? (m[2] === 'useCurve' ? cv.useCurve : cv.value)
                : ((cv.keys || [])[Number(m[2])] || {})[m[3]]
              if (got === undefined) continue
              const same = Math.abs(Number(got) - Number(want)) <= 1e-4
              if (!same) bad.push(`${op} 期望 ${want} 实际 ${got}`)
            }
            if (bad.length) setError(`这些曲线没写进包：${bad.slice(0, 4).join('；')}`)
          } catch { /* 对账失败不影响别的 */ }
          setTimeout(() => {
            try {
              call({ action: 'clientLog', lines: [{ lvl: 'info', ev: 'applyAfter', d: JSON.stringify({
                active,
                file: (((rc || {}).curves) || []).filter((c) => c.useCurve || c.value !== undefined).map((c) => ({
                  k: c.key, u: c.useCurve, v: c.value, keys: (c.keys || []).map((x) => [x.t, x.v]),
                })),
                panelEdits: (editsRef.current || {})[active] || null,
                curveDraft: (curveEditsRef.current || {})[active] || null,
              }) }] }).catch(() => {})
            } catch { /* ignore */ }
          }, 600)
          setCurveVer((n) => n + 1)
        } else {
          refresh(char).then(() => syncEdits(char, Object.keys(changed)))
        }
        // 曲线那一侧也要重读，否则开关/帧改完面板还标着"未写入"
        setCurveVer((n) => n + 1)
      }

      const install = async () => {
        setBusy(true)
        try {
          const res = await call({ action: 'install', char })
          if (!res.ok) setError(res.error || '安装失败')
          else {
            setNote(`已安装 ${res.installed.length} 个包：${res.installed.map((o) => `${o.name.slice(0, 8)}… ${o.md5.slice(0, 8)}`).join('，')}`)
            await refreshFileVals(char)
          // 曲线那一侧也要重读，否则开关/帧改完面板还标着"未写入"
          setCurveVer((n) => n + 1)
          }
        } catch (error) {
          setError(`安装出错: ${error.message}`)
        } finally {
          setBusy(false)
        }
        refresh(char).then(() => syncEdits(char))
      }

      const revert = async () => {
        setBusy(true)
        try {
          const res = await call({ action: 'revert', char })
          if (!res.ok) setError(res.error || '还原失败')
          else {
            setNote(`已还原 ${res.reverted.length} 个包：${res.reverted.map((o) => `${o.name.slice(0, 8)}… ${o.md5.slice(0, 8)}`).join('，')}`)
            await refreshFileVals(char)
          // 曲线那一侧也要重读，否则开关/帧改完面板还标着"未写入"
          setCurveVer((n) => n + 1)
          }
        } catch (error) {
          setError(`还原出错: ${error.message}`)
        } finally {
          setBusy(false)
        }
        refresh(char).then(() => syncEdits(char))
      }

      const rebuildTable = async () => {
        if (busy) return
        setBusy(true)
        setError('')
        try {
          const res = await call({ action: 'rebuildTable' })
          if (!res || !res.ok) {
            setError((res && res.error) || '按文件重建失败')
            return
          }
          const chars = (res.chars || []).length
          setNote(`值表已按文件重建：${res.rows} 行 / ${chars} 个角色`
            + (res.dropped ? `，丢掉 ${res.dropped} 行"包里已经是出厂值"的` : '')
            + (res.backup ? '\n旧表备份：' + String(res.backup).split('\\').pop() : '')
            + (res.problems && res.problems.length ? `\n有 ${res.problems.length} 个角色读不了，已跳过` : ''))
          await refresh()
        } catch (e) {
          setError(`按文件重建出错：${e.message}`)
        } finally {
          setBusy(false)
        }
      }

      const restore = useCallback(async () => {
        setBusy(true)
        try {
          const res = await call({ action: 'restore', char })
          if (!res.ok) setError(res.error || '还原失败')
          else {
            // 包回到原版了，面板也必须按文件重灌：不清草稿的话，
            // 你调过的每个值都会显示成"未写入"（包是原版，面板还是旧数）。
            setEdits({})
            setCurveEdits({})
            try {
              window.localStorage.removeItem(editsKey(char))
              window.localStorage.removeItem(`cloth-studio.curves.${char}`)
            } catch { /* ignore */ }
            await refreshFileVals(char)
            await syncEdits(char)
            setCurveVer((n) => n + 1)
            broadcastWipe()
            const arch = res.patches_backup ? `\n值表归档：${res.patches_backup}` : ''
            setNote(`已还原 ${res.restored.length} 个包：${res.restored.map((o) => `${o.name.slice(0, 8)}… ${o.md5.slice(0, 8)}`).join('，')}`
              + `\n已清空值表 ${res.patches_cleared ?? 0} 条、草稿 ${res.drafts_cleared ?? 0} 个；`
              + '面板已按出厂值重灌。' + arch)
          }
        } catch (error) {
          setError(`还原出错: ${error.message}`)
        } finally {
          setBusy(false)
        }
      }, [char, syncEdits, refreshFileVals])

      const label = (c) => c.label

      const rename = (value) => {
        if (!char) return
        setNames((cur) => {
          const next = { ...cur }
          if (value.trim()) next[char] = value.trim()
          else delete next[char]
          try { window.localStorage.setItem('cloth-studio.names', JSON.stringify(next)) } catch {}
          return next
        })
      }

      // 搜索词要归一化再比：用户照着占位符打 "1_05 / 107002"，
      // 字面 includes 一个都匹配不上，下拉列表会整个空掉（看着像"搜索没生效"）。
      const normQ = (t) => String(t || '').toLowerCase()
        .replace(/[\s/·|\\,，.]+/g, '_')
        .replace(/_+/g, '_')
        .replace(/^_|_$/g, '')
      const query = normQ(charQuery)
      const normName = (c) => normQ(c)
      const shownChars = query
        ? chars.filter((c) => {
            const i = c.lastIndexOf('_')
            const pretty = i > 0 ? `${c.slice(0, i).replace('_', ' · ')} · ${c.slice(i + 1)}` : c
            return normName(c).includes(query) || normQ(pretty).includes(query)
          })
        : chars

      const statusText = chars.length === 0
        ? (error ? '读不到角色，看下面的报错' : '加载中…')
        : (status?.modified
          ? `这个角色已改 ${status.modified} 个组件`
          : status?.entries ? '默认值（表里留着记录）'
          : status?.isPatched ? '未改（包里有其他改动）'
          : status?.isOriginal ? '原版'
          : status ? '状态未知' : '正在读取状态…')

      // 出厂值：后端在组件里带了 defaults，点一下就回到原值
      const defaults = (comps.find((c) => c.name === active) || {}).defaults || {}
      const resetOne = (key) => {
        const d = defaults[key]
        if (typeof d !== 'number' && typeof d !== 'boolean') return
        setParam(key, typeof d === 'boolean' ? d : Number(d))
      }
      const isDefault = (key) => {
        const d = defaults[key]
        if (d === undefined) return true
        const v = key === 'backstop' ? params.backstop : params[key]
        if (typeof v === 'boolean' || typeof d === 'boolean') return Boolean(v) === Boolean(d)
        return Math.abs(Number(v ?? 0) - Number(d)) <= 1e-9
      }
      const fmtVal = (v) => (typeof v === 'number'
        ? String(Math.round(v * 10000) / 10000)
        : (v === undefined ? '—' : String(v)))
      // 注意：文件里的数是 float32（0.4 → 0.4000000059604645），面板是 double（0.4）。
      // 用 1e-9 比会让"看起来一模一样"的两列永远判成"不一样"（文件对照栏就这么误报过）。
      const sameNum = (a, b) => {
        if (typeof a === 'boolean' || typeof b === 'boolean') return Boolean(a) === Boolean(b)
        if (typeof a !== 'number' || typeof b !== 'number') return a === b
        const d = Math.abs(a - b)
        return d <= 1e-6 || d <= Math.abs(b) * 1e-5
      }
      // 出厂值 / 文件里现在装着的值 / 面板上还没写入的值，三者不一样的列出来
      const diffRows = () => {
        if (!active) return []
        const f = (fileVals || {})[active]
        if (!f) return []
        const keys = new Set([...Object.keys(params || {}), ...Object.keys(f)])
        const rows = []
        for (const k of keys) {
          const pv = params[k]
          const fv = f[k]
          const dv = defaults[k]
          if (fv === undefined) continue
          const pf = pv === undefined ? true : sameNum(pv, fv)
          const fd = dv === undefined ? true : sameNum(fv, dv)
          if (pf && fd) continue
          rows.push({ k, pv, fv, dv, pf, fd })
        }
        return rows
      }
      const labelOf = (key) => (SLIDER_BY_KEY[key] ? SLIDER_BY_KEY[key].label : key)

      // ---- 曲线：只改现成的帧（不增删），序列化长度不变，走的是参数同一条写入路径
      const curveBase = (ck) => ((curveData && curveData.curves) || []).find((c) => c.key === ck)
      const curveOps = (name) => {
        const e = (curveEdits || {})[name] || {}
        const out = {}
        for (const [ck, v] of Object.entries(e)) {
          if (v.useCurve !== undefined) out[`@${ck}.useCurve`] = v.useCurve ? 1 : 0
          if (v.value !== undefined) out[`@${ck}.value`] = v.value
          for (const [i, kv] of Object.entries(v.keys || {})) {
            if (kv.t !== undefined) out[`@${ck}.k${i}.t`] = kv.t
            if (kv.v !== undefined) out[`@${ck}.k${i}.v`] = kv.v
          }
        }
        return out
      }
      // 导入包里带的是曲线列表：[{ key, useCurve, value, keys:[{t,v}] }]
      // → 写入键 @damping.useCurve / @damping.k0.v …
      const curveOpsOfList = (list) => {
        const out = {}
        for (const cv of (list || [])) {
          if (!cv || !cv.key) continue
          if (cv.useCurve !== undefined && cv.useCurve !== null) out[`@${cv.key}.useCurve`] = cv.useCurve ? 1 : 0
          if (cv.value !== undefined && cv.value !== null) out[`@${cv.key}.value`] = cv.value
          const ks = cv.keys || []
          for (let i = 0; i < ks.length; i++) {
            const k = ks[i] || {}
            if (k.t !== undefined && k.t !== null) out[`@${cv.key}.k${i}.t`] = k.t
            if (k.v !== undefined && k.v !== null) out[`@${cv.key}.k${i}.v`] = k.v
          }
        }
        return out
      }
      // 曲线末端值就是面板上的 *CurveTip（同一个字段），两处同时发必然互相覆盖
      const TIP_OF_CURVE = (() => {
        const m = {}
        for (const [tip, ck] of Object.entries(CURVE_OF_TIP)) m[ck] = tip
        return m
      })()
      const withCurveOps = (groups) => {
        const out = { ...(groups || {}) }
        for (const name of Object.keys(curveEdits || {})) {
          const ops = curveOps(name)
          if (!Object.keys(ops).length) continue
          const g = { ...(out[name] || {}) }
          // 曲线改了哪条，就把那条的 Tip 对齐成曲线的末帧值：
          // 用户若是直接拖的 Tip（g 里有值），反过来把末帧改成 Tip 的值。
          for (const [ck, tip] of Object.entries(TIP_OF_CURVE)) {
            const keyOps = Object.keys(ops)
              .map((k) => { const m = k.match(new RegExp('^@' + ck + '\\.k(\\d+)\\.v$')); return m ? [Number(m[1]), k] : null })
              .filter(Boolean)
              .sort((a, b) => a[0] - b[0])
            if (!keyOps.length) continue
            // 两边都动过时以**曲线草稿**为准：用户是在曲线编辑器里拖的帧，
            // 反过来用 Tip 覆盖末帧会让文件里的帧和面板草稿对不上（角标永不消失）。
            if (g[tip] !== undefined) g[tip] = Number(ops[keyOps[keyOps.length - 1][1]])
            else delete g[tip]
          }
          out[name] = { ...g, ...ops }
        }
        return out
      }
      // 当前组件上"和文件不一样"的曲线改动条数（给顶部总数用）
      const curveDirtyList = () => {
        if (!active) return []
        const e = (curveEdits || {})[active] || {}
        const out = []
        for (const c of ((curveData && curveData.curves) || [])) {
          const d = curveDiff(c, e[c.key])
          if (!d) continue
          const names = []
          if (d.useCurve !== undefined) names.push('生效开关')
          if (d.value !== undefined) names.push(`数值→${d.value}`)
          for (const [i, kv] of Object.entries(d.keys || {})) {
            if (kv.t !== undefined) names.push(`帧${i}.t→${kv.t}`)
            if (kv.v !== undefined) names.push(`帧${i}.v→${kv.v}`)
          }
          out.push({ key: c.key, label: c.label, names })
        }
        return out
      }
      const curveDirtyCount = () => curveDirtyList().length
      const setCurveField = (ck, patch) => {
        const name = active
        if (!name) return
        setCurveEdits((cur) => {
          const comp = { ...((cur || {})[name] || {}) }
          const prev = { ...(comp[ck] || {}) }
          if (patch.useCurve !== undefined) prev.useCurve = patch.useCurve
          if (patch.value !== undefined) prev.value = patch.value
          if (patch.tIdx !== undefined) {
            const keys = { ...(prev.keys || {}) }
            const one = { ...(keys[patch.tIdx] || {}) }
            if (patch.t !== undefined) one.t = patch.t
            if (patch.v !== undefined) one.v = patch.v
            keys[patch.tIdx] = one
            prev.keys = keys
          }
          comp[ck] = prev
          return { ...cur, [name]: comp }
        })
        // 和改参数一样自动勾上：写入只认勾选的组件，
        // 光改曲线不勾就永远写不进去，角标会一直挂"N 处未写入"。
        setTargets((cur) => (name && !cur.includes(name) ? [...cur, name] : cur))
        // 末帧的 value 就是 *CurveTip：改了帧，Tip 滑条也要跟着走，否则
        // 写入时两个值打架（后写覆盖），面板上 Tip 那块就一直标未写入
        const tip = TIP_OF_CURVE[ck]
        if (tip && patch.v !== undefined && patch.tIdx !== undefined) {
          const base = curveBase(ck)
          const nk = ((base && base.keys) || []).length
          if (nk && patch.tIdx === nk - 1) setParam(tip, patch.v)
        }
      }
      // 丢掉一条曲线的改动 → 回到包里现在的曲线（曲线没有单独的出厂快照，
      // 面板的"默认"就是文件现值；要回出厂得用底部的「还原原始文件」整包换回去）
      const resetCurve = (ck) => {
        if (!active) return
        setCurveEdits((cur) => {
          const comp = { ...((cur || {})[active] || {}) }
          if (!comp[ck]) return cur
          delete comp[ck]
          return { ...cur, [active]: comp }
        })
      }
      // 整块复原：这个组件所有曲线改动一次丢掉
      const resetCurvesAll = () => {
        if (!active) return
        setCurveEdits((cur) => {
          const comp = (cur || {})[active] || {}
          if (!Object.keys(comp).length) return cur
          return { ...cur, [active]: {} }
        })
      }

      // 面板上显示的值 = 本地改动 > 文件里的现值
      const curveField = (ck, field, idx) => {
        const e = ((curveEdits || {})[active] || {})[ck] || {}
        const base = curveBase(ck) || {}
        if (field === 'useCurve') return e.useCurve !== undefined ? e.useCurve : base.useCurve
        if (field === 'value') return e.value !== undefined ? e.value : base.value
        const one = (e.keys || {})[idx] || {}
        const k = (base.keys || [])[idx] || {}
        return field === 't' ? (one.t !== undefined ? one.t : k.t) : (one.v !== undefined ? one.v : k.v)
      }

      const resetBtn = (key, extraClass) => h('button', {
        className: `ct-reset${extraClass ? ` ${extraClass}` : ''}`,
        title: `还原为原值 ${defaults[key] === undefined ? '（未知）' : JSON.stringify(defaults[key])}`,
        disabled: defaults[key] === undefined || isDefault(key),
        onClick: () => resetOne(key),
      }, '↺')

      // 文件里的数是 float32（0.4 存成 0.4000000059604645），面板上是 double（0.4）。
      // 用 1e-9 比，任何被 float32 折过的值都会被判成"不一样"，角标就永远消不掉。
      // 用相对+绝对容差判断"算不算同一个数"。
      const valSame = (a, b) => sameNum(a, b)

      // 这个值改了、但文件里还是老数字 → 标"未写入"
      const fileValueOf = (name, key) => {
        const f = (fileVals || {})[name]
        if (f && f[key] !== undefined) return { val: f[key], known: true }
        const c = comps.find((x) => x.name === name)
        const v = ((c && c.params) || {})[key]
        return { val: v, known: false }
      }

      const unsavedBadge = (key) => {
        const c = comps.find((x) => x.name === active)
        if (!c) return null
        const fv = fileValueOf(active, key)
        const fileVal = fv.val
        const now = params[key]
        if (typeof now === 'boolean' || typeof fileVal === 'boolean') {
          if (now === undefined || fileVal === undefined) return null
          return Boolean(now) === Boolean(fileVal) ? null : h('em', {
            className: 'ct-unsaved', title: '改了还没写进文件（点安装才生效）',
          }, '未写入')
        }
        if (typeof now !== 'number' || typeof fileVal !== 'number') return null
        if (valSame(now, fileVal)) return null
        return h('em', { className: 'ct-unsaved', title: '改了还没写进文件（点安装才生效）' }, '未写入')
      }

      // 未写入明细：全部组件（以前只在"文件对照"里看得到当前这一个，
      // 数字挂在别的组件上时根本找不到）。
      const unsavedRows = (() => {
        const rows = []
        for (const c of comps || []) {
          const e = edits[c.name]
          if (!e) continue
          const base = { ...paramsOf(c), ...((fileVals || {})[c.name] || {}) }
          const d = diffEdits(base, e)
          for (const k of Object.keys(d)) {
            rows.push({ comp: c.name, suffix: c.suffix, key: k, want: d[k], file: base[k], curve: false })
          }
          if (c.name === active) {
            for (const x of curveDirtyList()) {
              rows.push({ comp: c.name, suffix: c.suffix, key: `@${x.key}`, want: x.names.join('、'), file: '', curve: true })
            }
          }
        }
        return rows
      })()
      const unsavedDetail = (comps || []).map((c) => {
        const e = edits[c.name]
        const base = { ...paramsOf(c), ...((fileVals || {})[c.name] || {}) }
        const keys = e ? Object.keys(diffEdits(base, e)) : []
        const curves = c.name === active ? curveDirtyCount() : 0
        return { name: c.name, keys, curves, n: keys.length + (curves ? 1 : 0) }
      }).filter((x) => x.n > 0)
      const unsavedTotal = unsavedDetail.reduce((n, x) => n + x.n, 0)
      const unsavedTip = unsavedDetail.length
        ? '这些值只在面板里，还没写进文件（点试算不写，安装才写）：\n'
          + unsavedDetail.slice(0, 8).map((x) => `${x.name}: ${x.keys.length ? x.keys.join('、') : ''}${
            x.curves ? `${x.keys.length ? ' + ' : ''}曲线 ${x.curves} 条` : ''}`).join('\n')
          + (unsavedDetail.some((x) => !targets.includes(x.name)) ? '\n（没勾选的组件不会被写入，勾上再点安装）' : '')
        : ''

      // 当前布型下"不生效"的参数：官方手册给了明确的限制清单，拖了也不会动，
      // 以前面板照常给滑条，用户会以为"改了没反应"是 bug（实测吐槽过）。
      const typeNo = Number(params.clothType ?? defaults.clothType ?? (current && current.clothType))
      const typeRule = PARAM_TYPE_OFF[typeNo] || null
      const offWhyOf = (k) => (typeRule && typeRule.off[k]) || null
      const offBadge = (k) => {
        const why = offWhyOf(k)
        return why ? h('em', { className: 'ct-off-badge', title: why }, '此型无效') : null
      }

      const paramNode = (key) => {
        const offWhy = offWhyOf(key)
        if (key === 'backstop') {
          return h('div', { className: 'ct-param', key, 'data-off': offWhy ? '1' : '0' },
            h('div', { className: 'ct-param-top' },
              h('label', { title: `${tooltipFor('backstop')}${offWhy ? `\n\n【当前布型不生效】${offWhy}` : ''}\n出厂 ${fmtVal(defaults.backstop)} · 文件 ${fmtVal(fileValueOf(active, 'backstop').val)} · 面板 ${fmtVal(params.backstop)}` },
                h('span', { className: 'ct-pname' }, '背挡开关 backstop'),
                offBadge('backstop'),
                unsavedBadge('backstop')),
              resetBtn(key)),
            h('div', { className: 'ct-param-ctl' },
              h('select', {
                className: 'ct-select',
                disabled: !!offWhy,
                title: offWhy || '',
                value: params.backstop ? 1 : 0,
                onChange: (e) => setParam('backstop', Number(e.target.value)),
              },
              h('option', { value: 1 }, '开'),
              h('option', { value: 0 }, '关'))))
        }
        const s = SLIDER_BY_KEY[key]
        const span = s.max - s.min
        // 轨道一律 0~1（0=最小、1=最大），真实区间只在换算时用；
        // 不然 friction 只能拖一半、springPower 只能拖 1/200，手感完全不对。
        const raw = Number(params[key] ?? s.min)
        const t = span > 0 ? Math.min(1, Math.max(0, (raw - s.min) / span)) : 0
        const stepT = span > 0 ? Math.max(1e-4, s.step / span) : 1
        const decimals = (String(s.step).split('.')[1] || '').length
        const toReal = (x) => Number((s.min + x * span).toFixed(decimals))
        return h('div', { className: 'ct-param', key,
          'data-default': isDefault(key) ? '1' : '0',
          'data-off': offWhy ? '1' : '0' },
          h('div', { className: 'ct-param-top' },
            h('label', { title: `${tooltipFor(key)}${offWhy ? `\n\n【当前布型不生效】${offWhy}` : ''}\n出厂 ${fmtVal(defaults[key])} · 文件 ${fmtVal(fileValueOf(active, key).val)} · 面板 ${fmtVal(params[key])}` },
              h('span', { className: 'ct-pname' }, s.label),
              offBadge(key),
              unsavedBadge(key),
              simBadge(key)),
            h('div', { className: 'ct-param-tools' },
              h('span', { className: 'ct-hint', title: '实际取值范围' },
                `${s.min}~${s.max}`),
              resetBtn(key),
              h('span', { className: 'ct-hint' }, '?'))),
          h('div', { className: 'ct-param-ctl' },
            h('input', {
              type: 'range',
              title: offWhy || tooltipFor(key),
              disabled: !!offWhy,
              min: 0, max: 1, step: stepT,
              value: t,
              onChange: (e) => setParam(key, toReal(Number(e.target.value))),
            }),
            h(NumField, {
              min: s.min, max: s.max, step: s.step,
              value: params[key] ?? 0,
              disabled: !!offWhy,
              onCommit: (v) => setParam(key, v),
            })))
      }

      // 首次初始化：整屏遮罩。以前只在提示行里写一句，眼睛一花就当没发生（实测），
      // 现在把整个界面盖住，写清楚阶段/进度/最后一行日志。
      const INIT_STAGE_CN = {
        start: '准备中', quick: '预筛候选包', scan: '扫描包体',
        prefabs: '枚举预制体', chars: '生成角色表',
        'setup_index.py': '生成角色表', 'build_index.py': '完整扫描包索引', done: '收尾',
      }
      const initPct = (initState && initState.total > 0)
        ? Math.max(2, Math.min(100, Math.round((initState.done / initState.total) * 100)))
        : 6
      // 扫包这一步能算出速度，就把"还剩多久"直接写出来，别让人对着转圈猜。
      const initEta = (() => {
        if (!initState || !initState.total || !initState.done || !initState.elapsed) return ''
        const rate = initState.done / Math.max(1, initState.elapsed)
        const left = Math.round((initState.total - initState.done) / Math.max(0.001, rate))
        if (!isFinite(left) || left <= 0) return ''
        return left >= 60 ? `${Math.floor(left / 60)} 分 ${left % 60} 秒` : `${left} 秒`
      })()
      const initLastLog = (initState && initState.lines && initState.lines.length)
        ? initState.lines[initState.lines.length - 1] : ''
      const [cfg, setCfg] = useState(null)
      const [cfgForm, setCfgForm] = useState(null)
      const [cfgBusy, setCfgBusy] = useState(false)
      const [cfgChecks, setCfgChecks] = useState(null)
      const [cfgNote, setCfgNote] = useState('')
      const [detected, setDetected] = useState(null)
      const [cfgForce, setCfgForce] = useState(false)
      const [cfgSkipped, setCfgSkipped] = useState(false)

      // 五种状态：预热中 / 填配置 / 等用户点 / 扫描中 / 索引好了在灌数据
      const bootMask = !initState.ready || (bootLoading && !comps.length)
      const booting = initReady && bootLoading && !comps.length
      const cfgPhase = !initState.ready && !initState.pending && !initState.running
      // 配置齐了就别再拦一次：直接进"开始初始化"，想看表单点「改配置」
      const cfgReady = !!(cfg && cfg.gameDir && cfg.unityCnKeySet)
      // 保存/跳过之后都停在"扫描页"等人点「开始初始化」，绝不自己开跑
      const showCfgForm = cfgPhase && (!cfgReady || cfgForce) && !cfgSkipped
      const indet = initState.pending || booting || initState.running
      const canClose = !initState.running

      // 首次启动向导第 1 步：路径 + Key（这两个不填，后面扫包必失败）
      const loadCfg = useCallback(async () => {
        try {
          const r = await call({ action: 'configGet' })
          if (!r || !r.ok) { setCfgNote((r && r.error) || '读配置失败'); return }
          setCfg(r.config || {})
          setCfgForm({
            gameDir: (r.config && r.config.gameDir) || '',
            launcherDir: (r.config && r.config.launcherDir) || '',
            cacheDir: (r.config && r.config.cacheDir) || '',
            keyDraft: '',
          })
        } catch (e) { setCfgNote(`读配置出错：${e.message}`) }
      }, [])

      const detectGame = useCallback(async () => {
        setCfgBusy(true); setDetected(null); setCfgNote('正在扫盘找 AzurPromilia…（最多 10 秒）')
        try {
          const r = await call({ action: 'configDetect' })
          if (!r || !r.ok) { setCfgNote((r && r.error) || '查找失败'); setDetected([]); return }
          const list = r.found || []
          setDetected(list)
          setCfgNote(list.length
            ? `找到 ${list.length} 个（日服排前面）：点一个填进去，再检查`
            : '没找到。手动填游戏根目录吧（里面应该有 *_Data 目录）')
          // 只有一个日服的就直接填上，省一次点击
          const jp = list.filter((x) => x.jp)
          if (jp.length === 1) {
            setCfgForm((cur) => ({ ...cur, gameDir: jp[0].game, launcherDir: jp[0].launcher || (cur && cur.launcherDir) || '' }))
          }
        } catch (e) { setCfgNote(`查找出错：${e.message}`); setDetected([]) }
        finally { setCfgBusy(false) }
      }, [])

      const saveCfg = useCallback(async (thenScan) => {
        setCfgBusy(true); setCfgChecks(null); setCfgNote('')
        try {
          const patch = {
            gameDir: (cfgForm && cfgForm.gameDir || '').trim(),
            launcherDir: (cfgForm && cfgForm.launcherDir || '').trim(),
            cacheDir: (cfgForm && cfgForm.cacheDir || '').trim(),
          }
          // 日服包体解的是 UnityCN 段，不是老的 aesKey
          if (cfgForm && cfgForm.keyDraft && cfgForm.keyDraft.trim()) patch.unityCnKey = cfgForm.keyDraft.trim()
          const saved = await call({ action: 'configSet', patch })
          if (!saved || !saved.ok) { setCfgNote(`保存失败：${(saved && saved.error) || '未知'}`); return }
          setCfg(saved.config || cfg)
          setCfgForm((cur) => ({ ...cur, keyDraft: '' }))
          const t = await call({ action: 'configTest' })
          const checks = (t && t.checks) || []
          setCfgChecks(checks)
          const bad = checks.filter((c) => !c.ok)
          setCfgNote(bad.length
            ? `有 ${bad.length} 项没过：${bad.map((c) => c.name).join('、')}（看下面明细）`
            : '全部通过，可以开始扫描了')
          // 保存成功 → 切到扫描页，扫不扫由用户点（实测：自动开跑会被当成 bug）
          if (!bad.length) {
            setCfgForce(false)
            setCfgSkipped(false)
          }
        } catch (e) { setCfgNote(`保存出错：${e.message}`) }
        finally { setCfgBusy(false) }
      }, [cfgForm, cfg, initRestart])

      // 进入第 1 步就把当前配置读出来填进去（只读一次，之后以表单为准）
      useEffect(() => {
        if (cfgPhase && !cfgForm) loadCfg()
      }, [cfgPhase, cfgForm, loadCfg])

      const cfgField = (label, key, hint, type) => h('div', { className: 'ct-field', key },
        h('span', null, label),
        h('input', {
          className: 'ct-input',
          type: type || 'text',
          value: (cfgForm && cfgForm[key]) || '',
          placeholder: hint || '',
          onChange: (e) => setCfgForm((cur) => ({ ...cur, [key]: e.target.value })),
        }))

      const initOverlay = bootMask && !initClosed
        ? h('div', { className: 'ct-init-mask' },
          h('div', { className: 'ct-init-card' },
            canClose
              ? h('button', {
                className: 'ct-init-x',
                title: '先不初始化，直接看界面（设置里点「初始化」还能再打开）',
                onClick: () => setInitClosed(true),
              }, '×')
              : null,
            h('div', { className: 'ct-init-title' },
              showCfgForm ? '第 1 步：填好路径和密钥'
                : booting ? '正在载入角色数据'
                  : (initState.pending ? '正在检查运行环境' : '首次初始化')),
            showCfgForm
              ? h('div', null,
                h('div', { className: 'ct-init-sub' },
                  '插件需要读取本机的游戏包体，先确认下面几项。'),
                cfgForm === null
                  ? h('div', { className: 'ct-init-log', style: { whiteSpace: 'normal' } },
                    '正在读本机配置…')
                  : null,
                cfgField('游戏根目录', 'gameDir', 'D:\\Games\\AzurPromiliaJP'),
                cfgField('启动器目录（可选）', 'launcherDir', 'D:\\Games\\AzurPromiliaJP_Launcher'),
                cfgField('UnityCN 密钥', 'keyDraft', (cfg && cfg.unityCnKeySet)
                  ? `已配置（尾 ${cfg.unityCnKeyTail || '****'}），留空表示不改`
                  : '32 位十六进制', 'password'),
                cfgField('缓存目录（可选）', 'cacheDir', '留空 = 插件目录下的 cache/'),
                h('div', { className: 'ct-init-actions', style: { marginTop: 14 } },
                  h('button', { className: 'ct-btn', disabled: cfgBusy, onClick: detectGame },
                    cfgBusy && detected === null ? '查找中…' : '自动查找游戏'),
                  h('button', {
                    className: 'ct-btn ct-btn-primary',
                    disabled: cfgBusy || !(cfgForm && cfgForm.gameDir),
                    title: '存进 local.config.json 并自检，然后进入第 2 步（扫描要再点一次）',
                    onClick: () => saveCfg(false),
                  }, cfgBusy ? '保存中…' : '保存并继续'),
                  h('button', {
                    className: 'ct-btn',
                    disabled: cfgBusy,
                    title: '配置我自己已经写好了，不保存、直接进入第 2 步',
                    onClick: () => { setCfgForce(false); setCfgSkipped(true) },
                  }, '跳过')),
                detected && detected.length
                  ? h('div', { className: 'ct-init-detected' }, detected.map((d) => h('button', {
                    key: d.data,
                    className: 'ct-init-detected-item',
                    onClick: () => setCfgForm((cur) => ({
                      ...cur, gameDir: d.game, launcherDir: d.launcher || cur.launcherDir,
                    })),
                  }, `${d.jp ? '日服' : '其他'} · ${d.game}`)))
                  : null,
                cfgChecks
                  ? h('div', { className: 'ct-init-checks' }, cfgChecks.map((c) => h('div', {
                    key: c.name, className: 'ct-init-check',
                    'data-ok': c.ok ? '1' : '0',
                  }, `${c.ok ? '✓' : '✗'} ${c.name}${c.detail ? ` — ${c.detail}` : ''}`)))
                  : null,
                h('div', { className: 'ct-init-log', style: { whiteSpace: 'normal' } }, cfgNote || ' '),
                h('div', { className: 'ct-init-tip' },
                  '找不准就打开游戏安装目录，看到 xxx_Data 文件夹的那一层就是游戏根目录。'))
              : h('div', null,
                h('div', { className: 'ct-init-sub' },
                  booting
                    ? '索引已就绪，正在把角色的组件和参数读进面板。冷读一个角色要十几秒，之后是毫秒级。'
                    : initState.pending
                      ? '正在启动解析进程，第一次要十几秒。'
                      : initState.running
                        ? '正在从游戏包体扫出角色表和预制体索引。这一步只做一次，通常几分钟；之后只在游戏更新后做增量。'
                        : '还没有生成角色列表。第一次使用需要先扫一遍游戏包体。'),
                h('div', { className: 'ct-init-bar' },
                  (initState.total > 0)
                    ? h('div', { className: 'ct-init-bar-in', style: { width: `${initPct}%` } })
                    : indet
                      ? h('div', { className: 'ct-init-bar-ind' })
                      : h('div', { className: 'ct-init-bar-in', style: { width: '0%' } })),
                h('div', { className: 'ct-init-stage' },
                  initState.pending ? '预热中…'
                    : booting ? `载入 ${char || '角色列表与组件'} …`
                      : initState.running
                        ? `${INIT_STAGE_CN[initState.stage] || initState.stage || '扫描中'}`
                          + (initState.total
                            ? ` · ${initState.done}/${initState.total}（${initPct}%）`
                            : '')
                          + (initEta ? ` · 剩余约 ${initEta}` : '')
                          + (initState.elapsed ? ` · 已用 ${initState.elapsed}s` : '')
                          + (initState.space
                            ? ` · 临时空间需 ${initState.space.need} MB / 剩 ${initState.space.free} MB`
                            : '')
                        : `待初始化 · 当前已有 ${(initState.artifacts || {}).chars || 0} 个角色`),
                initState.error && !booting
                  ? h('div', { className: 'ct-init-error' },
                    `上次扫描没跑完：${initState.error}`,
                    initState.errorHint
                      ? h('div', { className: 'ct-init-error-hint' }, initState.errorHint)
                      : null,
                    h('div', { className: 'ct-init-error-hint' },
                      initState.stage === 'blocked'
                        ? '先去「改配置」把缺的填上，再回来点开始初始化。'
                        : '看最后一行的日志；改完配置可以直接重试。'))
                  : h('div', { className: 'ct-init-log' }, initLastLog || ' '),
                h('div', { className: 'ct-init-actions' },
                  h('button', {
                    className: 'ct-btn ct-btn-primary',
                    disabled: initState.running || booting || initState.pending || !cfgReady,
                    title: cfgReady ? '' : '还没配置：先点「改配置」',
                    onClick: () => initRestart(false),
                  }, initState.running ? '正在跑…'
                    : (initState.ready ? '重新初始化' : '开始初始化')),
                  h('button', {
                    className: 'ct-btn',
                    disabled: initState.running || booting || initState.pending,
                    title: '重新预筛并扫一遍候选包，再生成角色表；预筛漏包、角色列表里找不到人时用',
                    onClick: () => initRestart(true),
                  }, '完整扫描（约 20 分钟）'),
                  h('button', {
                    className: 'ct-btn',
                    disabled: initState.running || booting || initState.pending,
                    onClick: () => { setCfgSkipped(false); setCfgForce(true); loadCfg() },
                    title: '回到第 1 步改路径/密钥',
                  }, '改配置'),
                  canClose
                    ? h('button', { className: 'ct-btn', onClick: () => setInitClosed(true) }, '关闭')
                    : null),
                h('div', { className: 'ct-init-tip' },
                  '首次扫描通常几分钟，之后只在游戏更新后重扫变动过的包。'))))
        : null

      return [
        h('div', { key: 'page', className: 'ct-page ct-with-preview' },
          h(Preview, { char, comps, targets, active, setActive, toggleName, edits }),
        h(FoldCard, { id: 'studio' },
          h('div', { className: 'ct-h1' }, '布料工作台'),
          h('div', { className: 'ct-fields', style: { marginTop: 6 } },
            h('button', { className: 'ct-btn', onClick: () => setWindowOpen(true) },
              '在大窗口里调参（更宽）'),
            h('span', { className: 'ct-hint' }, '侧边栏底部也有「布料」按钮')),
          h(DiagBox),
          h('div', { className: 'ct-sub' }, '调好的参数会写进等长补丁包：先「试算」看容器还塞不塞得下，再安装。改动前先关游戏。'),
          h('div', { className: 'ct-fields' },
            h('div', { className: 'ct-field' },
              h('span', null, '角色'),
              h('select', {
                className: 'ct-select',
                value: char,
                onChange: (e) => setChar(e.target.value),
              }, (char && shownChars.indexOf(char) < 0
                    ? [char, ...shownChars]   // 搜索筛掉了当前角色时也得留在选项里，否则
                    : shownChars).map((c) => { // select 会显示成第一项、看着像"没切过去"
                const i = c.lastIndexOf('_')
                const pretty = i > 0 ? `${c.slice(0, i).replace('_', ' · ')} · ${c.slice(i + 1)}` : c
                const nick = names[c]
                return h('option', { key: c, value: c }, nick ? `${nick} ｜ ${pretty}` : pretty)
              }))),
            h('div', { className: 'ct-field' },
              h('span', null, '搜索'),
              h('input', {
                className: 'ct-input',
                placeholder: '1_05 / 107002',
                value: charQuery,
                onChange: (e) => {
                  const q = e.target.value
                  setCharQuery(q)
                  const norm = (t) => String(t || '').toLowerCase()
                    .replace(/[\s/·|\\,，.]+/g, '_')
                    .replace(/_+/g, '_')
                    .replace(/^_|_$/g, '')
                  const k = norm(q)
                  if (!k) return
                  const hits = chars.filter((c) => norm(c).includes(k))
                  if (hits.length === 1) setChar(hits[0])
                },
              })),
            h('div', { className: 'ct-field' },
              h('span', null, '名字（存本地）'),
              h('input', {
                className: 'ct-input',
                placeholder: '认出来是谁就写这儿',
                value: (char && names[char]) || '',
                onChange: (e) => rename(e.target.value),
                disabled: !char,
              })),
          ),
          h('div', { className: 'ct-bar', style: { marginTop: 10 } },
            h('span', { className: 'ct-hint' }, statusText)),
          gameNotice
            ? h('div', {
              className: 'ct-hint',
              style: { color: '#ffb74d', marginTop: 6, display: 'flex', gap: 8, alignItems: 'center' },
            },
              h('span', null, gameNotice),
              h('button', {
                className: 'ct-btn ct-btn-mini',
                disabled: !!initState.running,
                title: '只重扫指纹变了的包（增量），不是「完整扫描」',
                onClick: () => { if (initRestartRef.current) initRestartRef.current(false) },
              }, initState.running ? '重扫中…' : '重新初始化'))
            : null,
        ),


        h('div', { className: 'ct-card' },
          h('div', { className: 'ct-h2' }, '组件'),
          h('div', { className: 'ct-bar' },
            h('button', { className: 'ct-btn', onClick: () => setTargets(comps.map((c) => c.name)) }, '全选'),
            h('button', { className: 'ct-btn', onClick: () => setTargets(active ? [active] : []) }, '只留这个'),
            h('button', { className: 'ct-btn', onClick: sameSuffix }, '同步到同部位'),
            h('button', { className: 'ct-btn', onClick: () => copyTo(targets) }, '同步到全部勾选'),
            h('span', { className: 'ct-hint' }, `已勾选 ${targets.length} / ${comps.length} 个组件`),
          ),
          comps.length
            ? h('div', { className: 'ct-list' }, comps.map((c) => h('div', {
                key: c.name,
                className: 'ct-comp',
                'data-active': c.name === active,
              },
              h('input', {
                type: 'checkbox',
                checked: targets.includes(c.name),
                onChange: () => toggleName(c.name),
              }),
              h('button', {
                className: 'ct-comp-name',
                title: c.name,
                onClick: () => setActive(c.name),
              }, label(c)),
              h('span', { className: 'ct-comp-suf' }, c.suffix || ''),
              // 只给「本该有上下物理」的部位挂提示：胸部 XX / ED 用骨链是这个角色独一份的
              // 特例（见 TECH.md §41），别的地方骨链是正常形态，标满屏反而看不见重点。
              (((edits[c.name] && edits[c.name].clothType) ?? (c.params && c.params.clothType) ?? c.clothType) === 1
                && ['XX', 'ED'].includes(String(c.suffix || '').toUpperCase()))
                ? h('span', {
                  className: 'ct-comp-type',
                  title: '这块是骨链（clothType=1）：只转骨骼、只有左右摆，没有上下形变。\n'
                    + '要上下弹就得在「物理类型」里改成骨弹簧，再装一次。',
                }, '骨链·无上下')
                : null,
            )))
            : h('div', { className: 'ct-hint', style: { marginTop: 10 } }, '还没读到组件'),
          h('div', { className: 'ct-fields', style: { marginTop: 12 } },
            h('div', { className: 'ct-field' },
              h('span', null, '标签（回车保存）'),
              h('input', {
                className: 'ct-input',
                value: labelDraft,
                placeholder: current?.auto || '',
                onChange: (e) => setLabelDraft(e.target.value),
                onBlur: saveLabel,
                onKeyDown: (e) => { if (e.key === 'Enter') e.currentTarget.blur() },
              })),
            h('div', { className: 'ct-field' },
              h('span', {
                title: '布料类型（clothType）：决定运行时走哪条求解路径，装进包才生效。\n'
                  + '骨弹簧＝骨骼带弹簧位移，有上下压弹；骨链＝只转骨骼，只有左右摆。',
              }, '物理类型'),
              h('select', {
                className: 'ct-select',
                disabled: !current,
                value: String(params.clothType ?? defaults.clothType ?? current?.clothType ?? ''),
                onChange: (e) => setParam('clothType', Number(e.target.value)),
              },
              CLOTH_TYPES.map((t) => h('option', { value: t.v, key: t.v }, t.name)),
              // 包里是别的值时也让它显示出来，不要静默回落到第一项
              (current && current.clothType !== null && current.clothType !== undefined
                && !typeInfoOf(current.clothType))
                ? h('option', { value: current.clothType, key: 'raw' },
                  `其它(${current.clothType})`)
                : null)),
            h('div', { className: 'ct-hint' },
              typeInfoOf(params.clothType ?? defaults.clothType ?? current?.clothType)
                ? typeInfoOf(params.clothType ?? defaults.clothType ?? current?.clothType).hint
                : '这个组件在包里没有类型字段（可能不是布料组件）'),
            (() => {
              const t = Number(params.clothType ?? defaults.clothType ?? (current && current.clothType))
              const rule = PARAM_TYPE_OFF[t]
              return rule
                ? h('div', { className: 'ct-hint ct-off-note' },
                  `本型已禁用（按官方手册）：${rule.summary}`)
                : null
            })()),
        ),

        h(BaseCard, { onSaved: () => setBaseVer((n) => n + 1) }),

        h(FoldCard, { id: 'tiers' },
          h('div', { className: 'ct-budget-top' },
            h('div', { className: 'ct-h2' }, '自动分档（按块）'),
            h('span', { className: 'ct-hint' },
              '按这块布的点数 / 杠杆长度 / 布型现算三档，只改这一块')),
          h(BlockTiers, { char, block: active, onApply: applyPlan, ver: baseVer }),
        ),

        h(FoldCard, { id: 'params' },
          h('div', { className: 'ct-bar' },
            h('div', { className: 'ct-h2', style: { margin: 0 } }, '参数'),
            unsavedTotal
              ? h('em', {
                className: 'ct-unsaved',
                title: unsavedTip,
              }, `${unsavedTotal} 处未写入`)
              : null,
            undoSnap
              ? h('button', {
                className: 'ct-btn ct-btn-mini',
                title: '把面板恢复成上一次覆盖（按文件刷新 / 套用档位 / 套用分档）之前的样子；只改界面，不会写文件',
                onClick: () => {
                  setEdits(undoSnap.edits || {})
                  if (undoSnap.active) setActive(undoSnap.active)
                  setNote('已恢复刷新前的面板数值；还没写进文件，确认后要再点应用')
                  setUndoSnap(null)
                },
              }, '撤销上次覆盖')
              : null,
            // 重扫时 ready 一直是 true，以前这个提示被 !initState.ready 挡掉，
            // 点了「重新初始化」之后面板上一行反馈都没有（实测被当成"没反应"）。
            initState && initState.running
              ? h('span', {
                className: 'ct-unsaved',
                title: '正在扫描包体生成角色表；跑完会自动刷新',
              }, `扫描中${initState.stage ? ` · ${initState.stage}` : ''}`
                + `${initState.total ? ` ${initState.done}/${initState.total}` : ''}…`)
              : null,
            initState && !initState.ready && !initState.running
              ? h('button', {
                className: 'ct-btn ct-btn-mini',
                title: '从包体生成角色表与预制体索引（首次使用才需要，通常几分钟；之后是增量）',
                onClick: () => initRestart(false),
              }, '开始初始化')
              : null,
            initState && !initState.ready && !initState.running
              ? h('button', {
                className: 'ct-btn ct-btn-mini',
                title: '把全部包 100% 扫一遍再生成角色表（预筛漏包、角色列表里找不到人时用，约 20 分钟）',
                onClick: () => initRestart(true),
              }, '完整扫描')
              : null,
            h('button', {
              className: 'ct-btn ct-btn-mini',
              title: '丢掉面板里没应用的改动，按文件里的真实值重新载入',
              onClick: reloadFromFile,
            }, '按文件重载'),
            h('button', {
              className: 'ct-btn ct-btn-mini',
              disabled: busy,
              title: '把参数、曲线、导入待装三份"未写入"全部丢掉（同时清服务端草稿），面板回到包里的值。只改界面，不动包',
              onClick: discardDrafts,
            }, '丢弃草稿'),
          ),
          (unsavedRows.length
            ? h('div', { className: 'ct-diff' },
              h('div', { className: 'ct-diff-head' },
                h('div', { className: 'ct-h3' }, '未写入明细（全部组件）'),
                h('span', { className: 'ct-hint' }, `${unsavedRows.length} 个键只在面板里，包里的还是"文件"列的值`),
                h('button', {
                  className: 'ct-btn ct-btn-mini',
                  title: '把面板和本地草稿里所有还没写入的改动全丢掉，全部按文件重灌（值表不动）',
                  onClick: () => discardDrafts(),
                }, '清空全部未写入')),
              h('table', { className: 'ct-diff-table' },
                h('thead', null, h('tr', null,
                  h('th', null, '组件'), h('th', null, '参数'), h('th', null, '面板'), h('th', null, '文件'), h('th', null, ''))),
                h('tbody', null, unsavedRows.map((r, i) => h('tr', { key: `${r.comp}|${r.key}|${i}` },
                  h('td', { title: r.comp }, r.suffix || r.comp.slice(-10)),
                  h('td', { title: tooltipFor(r.key) }, r.curve ? r.key : labelOf(r.key)),
                  h('td', null, fmtVal(r.want)),
                  h('td', null, fmtVal(r.file)),
                  h('td', null, r.curve
                    ? null
                    : h('button', {
                      className: 'ct-btn ct-btn-mini',
                      title: '把文件里的值放回面板（只改界面，不写文件）',
                      onClick: () => setParam(r.key, r.file),
                    }, '取文件')))))
              ))
            : null),
          (() => {
            const rows = diffRows()
            if (!rows.length) return null
            const dirty = rows.filter((r) => !r.pf).length
            return h('div', { className: 'ct-diff' },
              h('div', { className: 'ct-diff-head' },
                h('div', { className: 'ct-h3' }, '文件对照'),
                h('span', { className: 'ct-hint' },
                  '出厂 / 文件里现在装着 / 面板上 · ' +
                  (dirty ? `${dirty} 项面板和文件不一样（未写入）` : '面板和文件一致')),
                h('span', { className: 'ct-hint', style: { marginLeft: 'auto' } },
                  '“取文件”= 把包里现在的值放回面板，“取出厂”= 放回出厂值')),
              h('table', { className: 'ct-diff-table' },
                h('thead', null, h('tr', null,
                  h('th', null, '参数'), h('th', null, '出厂'),
                  h('th', null, '文件'), h('th', null, '面板'), h('th', null, ''))),
                h('tbody', null, rows.map((r) => h('tr', {
                  key: r.k,
                  className: r.pf ? '' : 'ct-diff-dirty',
                },
                h('td', { title: tooltipFor(r.k) }, labelOf(r.k)),
                h('td', null, fmtVal(r.dv)),
                h('td', null, fmtVal(r.fv)),
                h('td', null, fmtVal(r.pv)),
                h('td', null,
                  h('button', {
                    className: 'ct-btn ct-btn-mini',
                    disabled: r.pf,
                    title: r.pf ? '面板已经等于文件里的值' : '把文件里的值放回面板（只改界面，不写文件）',
                    onClick: () => setParam(r.k, r.fv),
                  }, '取文件'),
                  h('button', {
                    className: 'ct-btn ct-btn-mini',
                    disabled: r.dv === undefined || r.fd,
                    title: '把出厂值放回面板（只改界面，不写文件）',
                    onClick: () => setParam(r.k, r.dv),
                  }, '取出厂')))
              ))))
          })(),
          h('div', { className: 'ct-sub' },
            `正在编辑：${current ? label(current) : '未选组件'} · 鼠标停在参数名上看说明；数值框可直接输入，失焦或回车提交。`),
          (active && targets.length && !targets.includes(active))
            ? h('div', { className: 'ct-verdict ct-verdict-warn', style: { marginTop: 8 } },
                `注意：正在看的这个组件没被勾选，写入和试算只看勾选的 ${targets.length} 个。`
                + '改任意数值会自动把它勾上。')
            : null,
          h('div', { className: 'ct-groups' },
            GROUPS.map((group) => {
              const folded = !!fold[group.title]
              return h('div', { className: 'ct-group' + (folded ? ' ct-group-folded' : ''), key: group.title },
                h('div', {
                  className: 'ct-group-head',
                  onClick: () => setFold((f) => {
                    const next = { ...f, [group.title]: !f[group.title] }
                    writeFold(next)
                    return next
                  }),
                  title: folded ? '展开这一组' : '折叠起来（状态会记住）',
                },
                  h('span', { className: 'ct-caret' }, folded ? '▸' : '▾'),
                  h('div', { className: 'ct-h3' }, group.title),
                  h('span', { className: 'ct-hint' }, `${group.keys.length} 项`),
                  h('button', {
                    className: 'ct-btn ct-btn-mini',
                    title: '把这一组全部还原成出厂值（只改面板）',
                    onClick: (e) => {
                      if (e && e.stopPropagation) e.stopPropagation()
                      resetGroup(group)
                    },
                  }, '还原该组')),
                folded ? null : group.keys.map((key) => paramNode(key)))
            }),
          ),
        ),

        h(FoldCard, { id: 'io' },
          h('div', { className: 'ct-budget-top' },
            h('div', { className: 'ct-h2' }, '参数导入导出'),
            h('span', { className: 'ct-hint' }, 'JSON · 按角色 ID 归档')),
          importJob
            ? h('div', { className: 'ct-import-run' },
              h('div', { className: 'ct-import-run-bar' },
                h('i', { style: { width: `${Math.round((importJob.i / Math.max(1, importJob.total)) * 100)}%` } })),
              h('div', { className: 'ct-import-run-text' },
                `导入中 ${importJob.i}/${importJob.total}${importJob.char ? ` · ${importJob.char}` : ''}`,
                h('span', { className: 'ct-hint' }, ' 每个角色要读一次文件值才知道有没有差异，别关页面')))
            : (importResult
              ? h('div', { className: 'ct-import-done' },
                h('b', null, `导入完成：${importResult.chars} 个角色`),
                h('div', null,
                  `当前角色 ${importResult.hit} 个组件有参数改动`
                  + (importResult.curveHit ? `、${importResult.curveHit} 个组件带曲线` : '')
                  + (importResult.stored ? `；${importResult.stored} 个角色留着待装` : '')
                  + (importResult.skipped ? `；${importResult.skipped} 个和文件一样已跳过` : '')),
                h('div', { className: 'ct-hint' },
                  importResult.stored || importResult.hit
                    ? '改动只在面板里，没写包：确认后点底部「安装全部」'
                    : '这个文件里的值和包里现在一样，不需要安装'))
              : null),
          h('div', { className: 'ct-bar' },
            h('button', {
              className: 'ct-btn',
              disabled: !char || !!importJob,
              title: `导出 ${char || '当前角色'} 的所有组件参数`,
              onClick: exportCurrent,
            }, '导出当前角色'),
            h('button', {
              className: 'ct-btn',
              disabled: busy || !chars.length || !!importJob,
              title: '把每个角色的组件都读一遍再打包，角色多时会慢',
              onClick: exportAll,
            }, `导出全部角色（${chars.length}）`),
            h('label', {
              className: 'ct-btn ct-btn-file' + (importJob ? ' ct-btn-disabled' : ''),
              title: importJob ? '正在导入，等这次跑完' : '选择之前导出的 .json（参数 + 曲线）',
            },
              '导入 JSON',
              h('input', {
                type: 'file',
                accept: 'application/json,.json',
                style: { display: 'none' },
                onChange: (e) => {
                  const f = e.target.files && e.target.files[0]
                  if (f && !importJob) importFile(f)
                  try { e.target.value = '' } catch { /* ignore */ }
                },
              }))),
          h('div', { className: 'ct-hint' }, ioNote
            || '导出的是面板上的值；导入只把「和文件里不一样」的键算作改动，会先落在面板里，确认后再应用/安装。'),
        ),

        h(FoldCard, { id: 'curve' },
          h('div', { className: 'ct-budget-top' },
            h('div', { className: 'ct-h2' }, '参数曲线'),
            h('span', { className: 'ct-hint' },
              current ? `${label(current)} · 被带动一下之后的位移响应` : '先选一个组件')),
          h(CurveCard, { params, dyn }),
          h('div', { className: 'ct-sub' },
            '横轴时间 1.3 秒，纵轴是偏离静平衡的位移。蓝线是实际响应，虚线是衰减包络。' +
            '调整阻尼/刚度/平滑时曲线会立刻变。'),
        ),

        h(FoldCard, { id: 'rawcurve' },
          h('div', { className: 'ct-budget-top' },
            h('div', { className: 'ct-h2' }, '资源里的曲线'),
            curveDirtyCount()
              ? h('em', {
                className: 'ct-unsaved',
                title: '曲线改了还没写进文件（点安装才生效）：\n'
                  + curveDirtyList().map((x) => `${x.label}: ${x.names.join('、')}`).join('\n'),
              }, `${curveDirtyCount()} 处未写入`)
              : null,
            h('button', {
              className: 'ct-btn ct-btn-mini',
              title: '重新从包里读一次曲线（角标看着不对时点这个）',
              onClick: () => { reloadCurves(active); setCurveVer((n) => n + 1) },
            }, '重读'),
            h('button', {
              className: 'ct-btn ct-btn-mini',
              disabled: !curveDirtyCount(),
              title: '把这个组件所有曲线改动丢掉，回到包里现在的曲线（只改面板，不写文件）',
              onClick: resetCurvesAll,
            }, '全部复原'),
            h('span', { className: 'ct-hint' },
              curveData && curveData.ok
                ? `${String(curveData.component || '').slice(-20)} · ${(curveData.curves || []).length} 条`
                : '先选一个组件'),
            h('em', {
              className: 'ct-nosim',
              title: '2D 预览的求解器没有“沿布料的深度”这一维，曲线形状看不到变化；'
                + '只有数值（和参数页里的滑条）会进模拟。曲线要进游戏才看得出。',
            }, '预览无效')),
          curveData && curveData.ok
            ? h('div', { className: 'ct-curves' }, (curveData.curves || []).map((c) => {
              const on = Number(curveField(c.key, 'useCurve') ?? 0) ? 1 : 0
              const keys = (c.keys || []).map((k, i) => ({
                t: Number(curveField(c.key, 't', i) ?? k.t),
                v: Number(curveField(c.key, 'v', i) ?? k.v),
              }))
              const changed = !!curveDiff(c, ((curveEdits || {})[active] || {})[c.key])
              return h('div', {
                key: c.key,
                className: 'ct-curve-box',
                'data-on': on ? '1' : '0',
              },
              h('div', { className: 'ct-curve-label' },
                h('span', null, c.label, changed
                  ? h('em', { className: 'ct-unsaved', style: { marginLeft: 6 } }, '已改')
                  : null),
                h('button', {
                  className: 'ct-reset',
                  disabled: !changed,
                  title: changed
                    ? '丢掉这一条曲线的改动，回到包里现在的曲线（只改面板，不写文件）'
                    : '这一条和文件里一致',
                  onClick: () => resetCurve(c.key),
                }, '↺'),
                h('label', { className: 'ct-curve-on', title: 'useCurve：0=这条曲线不参与，1=参与（实际值 = 数值 × 曲线(t)）' },
                  h('input', {
                    type: 'checkbox',
                    checked: !!on,
                    onChange: (e) => setCurveField(c.key, { useCurve: e.target.checked ? 1 : 0 }),
                  }),
                  h('span', null, on ? '生效' : '未生效'))),
              h(KeyframePainter, { keys }),
              h('div', { className: 'ct-curve-edit' },
                h('span', { className: 'ct-hint' }, '数值'),
                h(NumField, {
                  min: 0, max: 100, step: 0.001,
                  value: Number(curveField(c.key, 'value') ?? c.value ?? 0),
                  onCommit: (v) => setCurveField(c.key, { value: v }),
                }),
                ...(c.keys || []).map((_k, i) => h('span', { key: `k${i}`, className: 'ct-curve-kf' },
                  h('span', { className: 'ct-hint' }, `帧${i}`),
                  h('span', { className: 'ct-hint' }, 't'),
                  h(NumField, {
                    min: 0, max: 1, step: 0.001,
                    value: Number(curveField(c.key, 't', i) ?? 0),
                    onCommit: (v) => setCurveField(c.key, { tIdx: i, t: v }),
                  }),
                  h('span', { className: 'ct-hint' }, 'v'),
                  h(NumField, {
                    min: -10, max: 10, step: 0.001,
                    value: Number(curveField(c.key, 'v', i) ?? 0),
                    onCommit: (v) => setCurveField(c.key, { tIdx: i, v }),
                  })))),
              )
            }))
            : h('div', { className: 'ct-sub' }, '载入中…'),
          h('div', { className: 'ct-sub' },
            '资源里 AnimationCurve 的真实关键帧：t=0 根部、t=1 末端，实际值 = 数值 × 曲线(t)。' +
            '这里能改“数值 / useCurve / 现成帧的 t、v”，不能增删帧（帧数变了序列化长度就变，会破坏块布局）。' +
            '蓝框=这条正在生效。'),
        ),

        h(FoldCard, { id: 'budget' },
          h('div', { className: 'ct-budget-top' },
            h('span', { className: 'ct-hint' }, '容器余量（1 点 = 1 字节，各块独立）'),
            budgetBusy
              ? h('span', { className: 'ct-points' }, '…')
              : budget?.ok && budget.spare != null
                ? h('span', { className: 'ct-points', 'data-ok': budget.spare >= 0 },
                    budget.spare >= 0 ? `+${budget.spare} 点` : `需扩容 ${-budget.spare}`)
                : h('span', { className: 'ct-points', 'data-ok': true },
                    budgetBusy ? '计算中…'
                      : budget?.ok ? '无改动（和现有文件一致）'
                        : '—'),
          ),
          budget?.ok ? h('div', { className: 'ct-blocks' },
            (budget.blocks || []).map((b) => h('div', {
              key: `${b.part}-${b.block}`,
              className: 'ct-block',
              'data-ok': b.ok,
            },
            h('span', null, `块 @${b.part}`),
            h('span', null, `${b.used} / ${b.cs}`),
            h('b', null, `${b.headroom >= 0 ? '+' : ''}${b.headroom}`),
            h('span', { className: 'ct-hint' }, (b.suffixes || []).join(' ')),
            )),
          ) : null,
        ),

        h('div', { className: 'ct-card' },
          h('div', { className: 'ct-actions' },
            h('button', {
              className: 'ct-btn',
              disabled: busy,
              title: '只算容器塞不塞得下，不写文件、不改包；值会留在面板里（并自动存草稿）',
              onClick: () => apply(false),
            }, '试算'),
            h('button', { className: 'ct-btn', 'data-primary': true, disabled: busy, onClick: () => apply(true) }, '试算并安装'),
            h('button', {
              className: 'ct-btn',
              disabled: busy,
              title: '塞不下时自动牺牲同块的非胸部组件来腾空间，胸部参数保持不变',
              onClick: () => apply(true, true),
            }, '智能适配并安装'),
            h('button', {
              className: 'ct-btn',
              disabled: busy || !!installAllWhy,
              title: installAllWhy || `把 ${installAllN} 个角色的改动一次装完（${installAllParts}）：`
                + '走智能适配（优先扩容，扩不出来才牺牲非胸部组件），会写包',

              onClick: () => setConfirmAll(true),
            }, installJob ? `安装中 ${installJob.i}/${installJob.total}…` : `安装全部（${installAllN}）`),
            h('label', {
              className: 'ct-check',
              title: '预览副本在 StreamingAssets 里，受启动器"文件大小"校验限制，'
                + '长度不能变，而那段已经压到零余量，塞不进改动。默认关闭。',
            },
              h('input', {
                type: 'checkbox',
                checked: syncPreview,
                disabled: busy,
                onChange: (e) => { setSyncPreview(e.target.checked); writeFlag('syncPreview', e.target.checked) },
              }),
              h('span', null, '同时同步预览副本'),
            ),
            h('button', {
              className: 'ct-btn',
              disabled: busy,
              title: '把值表里已经记下的补丁重新装一遍（游戏更新覆盖后用）。'
                + '装的是值表内容，不是面板上还没写入的新值。',
              onClick: install,
            }, '重装值表补丁'),
            h('button', {
              className: 'ct-btn',
              disabled: busy,
              title: '把这个角色调过的值改回出厂值。会先存一份值表备份。',
              onClick: () => setConfirmDanger('revert'),
            }, '还原这个角色'),
            h('button', {
              className: 'ct-btn ct-danger',
              disabled: busy,
              title: '一切回出厂：所有包换回原始字节、manifest 回原版、值表清空、面板草稿清空（值表会先归档一份）。',
              onClick: () => setConfirmDanger('restore'),
              }, '还原原始文件'),
            h('button', {
              className: 'ct-btn ct-btn-mini',
              disabled: busy,
              title: '用游戏包里现在装着的值重写整张值表（包里已经是出厂值的行会被丢掉，旧表先备份）',
              onClick: () => setConfirmDanger('rebuild'),
            }, '按文件重建值表'),
          ),
          confirmDanger ? h('div', { className: 'ct-confirm' },
            h('span', null, confirmDanger === 'restore'
              ? '确认一切回出厂？会做四件事：① 所有包换回原始字节 ② manifest / .hash 回原版 '
                + '③ 值表清空（所有角色调好的参数） ④ 面板草稿和未写入的改动清空。'
                + '值表会先归档成 output/patches_backup_restore_*.json，想找回旧参数可以从那里捞；除此之外不能撤回。'
              : confirmDanger === 'rebuild'
                ? '确认按文件重建值表？会用包里现在装着的值重写整张表，包里等于出厂值的行会被丢掉（旧表自动存一份）。'
                : '确认把这个角色的改动改回出厂值？它调过的数就没了（会先存一份值表备份）。'),
            h('button', {
              className: 'ct-btn ct-danger',
              'data-primary': true,
              disabled: busy,
              onClick: () => {
                const kind = confirmDanger
                setConfirmDanger(null)
                if (kind === 'restore') restore()
                else if (kind === 'rebuild') rebuildTable()
                else revert()
              },
            }, confirmDanger === 'restore' ? '确认还原原始文件'
              : confirmDanger === 'rebuild' ? '确认按文件重建' : '确认还原这个角色'),
            h('button', { className: 'ct-btn', onClick: () => setConfirmDanger(null) }, '取消'),
          ) : null,
          confirmAll ? h('div', { className: 'ct-confirm' },
            h('span', null, `确认把 ${installAllN} 个角色的改动装进游戏（${installAllParts}）？`
              + '走智能适配：先扩容，扩不出来才牺牲非胸部组件。安装会写包，请先完全退出游戏。'),
            h('button', { className: 'ct-btn', 'data-primary': true, disabled: busy, onClick: installAll }, '确认安装'),
            h('button', { className: 'ct-btn', onClick: () => setConfirmAll(false) }, '取消'),
          ) : null,
          (note || error) ? h('div', { className: 'ct-status', style: { marginTop: 10 } },
            note ? h('div', null, note) : null,
            error ? h('div', { className: 'ct-err' }, error) : null,
          ) : null,
        ),
      ), initOverlay]
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.effect(() => {
          const tag = document.createElement('style')
          tag.dataset.clothStudio = 'true'
          tag.textContent = CSS
          document.head.append(tag)
          return () => tag.remove()
        }, 'cloth-studio: styles')
        // 兜住整个页面里的未捕获异常：至少留一条带 trace 的记录，而不是只在控制台闪一下
        ctx.effect(() => {
          const onError = (event) => {
            reportError('window.error', event.error || new Error(event.message || 'unknown'), {
              file: event.filename,
              line: event.lineno,
              col: event.colno,
            })
          }
          const onRejection = (event) => {
            const reason = event.reason
            reportError('unhandledrejection', reason instanceof Error ? reason : new Error(String(reason)), null)
          }
          window.addEventListener('error', onError)
          window.addEventListener('unhandledrejection', onRejection)
          return () => {
            window.removeEventListener('error', onError)
            window.removeEventListener('unhandledrejection', onRejection)
          }
        }, 'cloth-studio: error hooks')

        ctx.slots.inject('settings.section', () => ctx.slots.register({
          name: 'settings.section',
          id: 'cloth-studio',
          order: 24,
          label: '布料工作台（测试）',
        }, Panel))
        // 宽窗口浮层（frame-wide，盖在所有列之上）+ 侧边栏底部的开关。
        // 两个槽位任一不存在都不影响插件，所以各自 try 住，别把整块注册带崩。
        try {
          ctx.slots.inject('shell.overlay', () => ctx.slots.register({
            name: 'shell.overlay',
            id: 'cloth-studio-window',
            order: 70,
            label: '布料工作台（测试）窗口',
          }, WindowLayer))
        } catch (e) { /* 老版本没有这个槽位 */ }
        try {
          ctx.slots.inject('sidebar.footer.action', () => ctx.slots.register({
            name: 'sidebar.footer.action',
            id: 'cloth-studio-open',
            order: 20,
            label: '布料参数',
          }, SideButton))
        } catch (e) { /* 老版本没有这个槽位 */ }
      },
    }
  },
})
