"use client"

import { Combobox } from "@base-ui/react/combobox"
import { RiArrowDownSLine, RiCheckLine, RiCloseLine } from "@remixicon/react"

import { Button } from "@/components/ui/button"
import { TASKS, type SourceChoice, type SourceTask } from "@/lib/agent-task"
import type { Translate } from "@/lib/i18n"

export function AgentTarget({
  t,
  sources,
  source,
  task,
  busy,
  onSource,
  onTask,
}: {
  t: Translate
  sources: SourceChoice[]
  source: SourceChoice | null
  task: SourceTask
  busy: boolean
  onSource: (source: SourceChoice | null) => void
  onTask: (task: SourceTask) => void
}) {
  const labels = {
    diagnose: t("Diagnose", "诊断"),
    fix: t("Fix", "修复"),
    optimize: t("Optimize", "优化"),
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Combobox.Root
        items={sources}
        value={source}
        onValueChange={onSource}
        itemToStringLabel={(s) => `${s.name} · ${s.key}`}
        isItemEqualToValue={(a, b) => a.key === b.key}
        disabled={busy}
        autoHighlight
      >
        <div className="flex w-full min-w-0 items-center gap-1 sm:w-auto sm:flex-1">
          <Combobox.Trigger
            type="button"
            aria-label={
              source
                ? t(
                    `Choose a source, ${source.name} · ${source.key}`,
                    `选择源，${source.name} · ${source.key}`
                  )
                : t("Choose a source (optional)", "选择源（可选）")
            }
            className="flex h-10 min-w-0 flex-1 items-center justify-between gap-2 rounded-3xl bg-input/50 px-3 text-sm outline-none focus-visible:ring-3 focus-visible:ring-ring/30"
          >
            <span className="truncate">
              <Combobox.Value
                placeholder={t("Choose a source (optional)", "选择源（可选）")}
              />
            </span>
            <RiArrowDownSLine className="size-4 shrink-0" />
          </Combobox.Trigger>
          {source && (
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              disabled={busy}
              aria-label={t("Clear source", "清除源")}
              onClick={() => onSource(null)}
            >
              <RiCloseLine />
            </Button>
          )}
        </div>
        <Combobox.Portal>
          <Combobox.Positioner sideOffset={5} className="z-50">
            <Combobox.Popup className="w-(--anchor-width) max-w-[90vw] min-w-[min(16rem,90vw)] rounded-2xl bg-popover p-2 text-sm text-popover-foreground shadow-lg ring-1 ring-foreground/10">
              <Combobox.Input
                aria-label={t("Search sources", "搜索源")}
                placeholder={t("Search by name or key", "搜索名称或源标识")}
                className="mb-1 h-9 w-full rounded-xl bg-input/50 px-3 text-base outline-none focus-visible:ring-2 focus-visible:ring-ring/40 md:text-sm"
              />
              <Combobox.Empty className="text-center text-muted-foreground not-empty:py-4">
                {t("No sources found", "找不到符合条件的源")}
              </Combobox.Empty>
              <Combobox.List className="max-h-[min(16rem,40dvh)] overflow-y-auto overscroll-contain">
                {(s: SourceChoice) => (
                  <Combobox.Item
                    key={s.key}
                    value={s}
                    className="flex cursor-pointer items-center gap-2 rounded-xl px-3 py-2 data-highlighted:bg-muted"
                  >
                    <span className="min-w-0 flex-1 truncate">
                      {s.name}{" "}
                      <span className="font-mono text-xs text-muted-foreground">
                        {s.key}
                      </span>
                    </span>
                    <span className="text-xs text-muted-foreground">
                      {s.status}
                    </span>
                    <Combobox.ItemIndicator>
                      <RiCheckLine className="size-4" />
                    </Combobox.ItemIndicator>
                  </Combobox.Item>
                )}
              </Combobox.List>
            </Combobox.Popup>
          </Combobox.Positioner>
        </Combobox.Portal>
      </Combobox.Root>
      {source && (
        <div
          role="group"
          aria-label={t("Task", "任务")}
          className="flex max-w-full flex-wrap gap-1 rounded-2xl bg-muted p-1"
        >
          {TASKS.map((key) => (
            <Button
              key={key}
              type="button"
              size="sm"
              variant={task === key ? "default" : "ghost"}
              aria-pressed={task === key}
              disabled={busy}
              onClick={() => onTask(key)}
            >
              {labels[key]}
            </Button>
          ))}
        </div>
      )}
    </div>
  )
}
