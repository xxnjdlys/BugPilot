'use strict'
// BugPilot 受信出码子进程，由工具专用 Node.js 在 Seatbelt 内运行。
//
// stdin 读入一份 JSON（含私钥），用锁定版 miniprogram-ci 调用 ci.preview，二维码从
// qrcodeOutputDest 落盘。私钥只经 stdin 进入内存：不进 argv、环境、文件；不打印
// ci.preview 的返回对象（内含二维码 base64），失败只输出预分类原因。
const fs = require('node:fs')
const path = require('node:path')

const input = JSON.parse(fs.readFileSync(0, 'utf8'))
const ci = require(path.join(input.tool, 'node_modules', 'miniprogram-ci'))

// 预分类：数据库与页面只写简明中文原因，不保存原始异常。
function classify(text) {
  if (/白名单|whitelist|invalid\s*ip|ip\s+not/i.test(text)) return 'ip_whitelist'
  if (/私钥|private\s*key|签名|signature|decrypt/i.test(text)) return 'invalid_key'
  if (/包体|超限|超过.*(大小|限制)|size.*(limit|exceed)|too\s*large|exceed/i.test(text))
    return 'package_too_large'
  if (/\bCOS\b|cos\.|upload.*cos/i.test(text)) return 'cos'
  if (
    /ENOTFOUND|ETIMEDOUT|ECONNRESET|ECONNREFUSED|EAI_AGAIN|socket hang up|network|timeout|getaddrinfo|certificate/i.test(
      text,
    )
  )
    return 'network'
  return 'other'
}

// 净化后的 project.config.json 编译开关如何交给 ci.preview：
// - project：useProjectConfig（存在于 2.1.31 的 ICompileSettings），由锁定版回归测试固定；
// - explicit：文档化的显式映射 es6→es6、enhance→es7、minified→minify、postcss→autoPrefixWXSS，
//   minifyWXML/minifyWXSS 同名。enhance/minified/postcss 不得作为 CI 键名原样直传。
function compileSetting(input) {
  const setting = input.setting || {}
  if (input.mode === 'explicit') {
    return {
      es6: !!setting.es6,
      es7: !!setting.enhance,
      minify: !!setting.minified,
      autoPrefixWXSS: !!setting.postcss,
      minifyWXML: !!setting.minifyWXML,
      minifyWXSS: !!setting.minifyWXSS,
    }
  }
  return { useProjectConfig: true }
}

async function main() {
  const project = new ci.Project({
    appid: input.appid,
    type: 'miniProgram',
    projectPath: input.projectPath,
    privateKey: input.privateKey,
  })
  // 2.1.31 只在顶层选项 bigPackageSizeSupport 为真时才向微信申请大包上限，
  // 仅写在 project.config.json 里不生效，所以这里随净化后的设置显式传入。
  return ci.preview({
    project,
    robot: input.robot,
    desc: input.desc,
    qrcodeFormat: 'image',
    qrcodeOutputDest: input.qrcodeOutputDest,
    setting: compileSetting(input),
    bigPackageSizeSupport: !!(input.setting || {}).bigPackageSizeSupport,
  })
}

main().then(
  () => {
    fs.writeFileSync(input.statusPath, JSON.stringify({ ok: true }))
    process.exit(0)
  },
  (error) => {
    const kind = classify(error && error.message ? String(error.message) : String(error))
    try {
      fs.writeFileSync(input.statusPath, JSON.stringify({ ok: false, kind }))
    } catch {
      // 状态文件写不进去时只剩退出码，父进程按“微信出码失败”处理。
    }
    process.stderr.write(`miniprogram-ci 出码失败（${kind}）\n`)
    process.exit(1)
  },
)
