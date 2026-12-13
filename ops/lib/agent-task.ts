import type { Translate } from "@/lib/i18n"

export const TASKS = ["diagnose", "fix", "optimize"] as const
export type SourceTask = (typeof TASKS)[number]
export type SourceChoice = { key: string; name: string; status: string }

export function taskPrompt(t: Translate, task: SourceTask, key: string) {
  const prompts = {
    diagnose: t(
      `Diagnose ${key}. Check recent runs and test it in the sandbox. Explain the cause and next steps without proposing a patch.`,
      `诊断 ${key}。查看最近几轮记录，在沙箱里试抓，说明原因和下一步建议，先不提交补丁。`
    ),
    fix: t(
      `Fix ${key}. Check recent runs, reproduce the problem in the sandbox and propose a minimal tested patch for review.`,
      `修复 ${key}。检查最近几轮记录，在沙箱里复现问题，提交经过验证的最小改动供我审核。`
    ),
    optimize: t(
      `Optimize ${key}. Check latency and reliability, preserve the output fields and coverage, and compare sandbox results before and after any proposed change.`,
      `优化 ${key}。检查耗时和稳定性，保留原有输出字段和采集范围，用沙箱结果对比改动前后的表现。`
    ),
  }
  return prompts[task]
}
