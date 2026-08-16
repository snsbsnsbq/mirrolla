import { useEffect, useLayoutEffect, useRef, useState } from "react"
import { createPortal } from "react-dom"
import { MoreHorizontal } from "lucide-react"

import { cn } from "@/lib/utils"

const PRIMARY_PROMPTS = [
  "Чем ты можешь мне помочь?",
  "Сделай аналитический отчёт.",
  "Какие товары заканчиваются?",
  "Почему снизились продажи товара?",
  "Что нужно заказать в производство?",
] as const

const MORE_PROMPTS = [
  "Какие товары растут быстрее рынка?",
  "Какие отзывы требуют реакции?",
  "Какие товары требуют изменения цены?",
  "Какие остатки по товарам сейчас в 1С?",
  "Покажи продажи из 1С",
  "Покажи карточки товаров из 1С",
  "Какая информация о продукции есть в 1С?",
] as const

const TOOLTIP_WIDTH = 288
const TOOLTIP_GAP = 8

function PromptChip({
  label,
  onSelect,
}: {
  label: string
  onSelect: (text: string) => void
}) {
  return (
    <button
      type="button"
      onClick={() => onSelect(label)}
      className={cn(
        "rounded-full border bg-background px-3.5 py-1.5 text-left text-sm text-foreground",
        "shadow-xs transition-colors hover:bg-muted"
      )}
    >
      {label}
    </button>
  )
}

export function QuickPrompts({
  onSelect,
}: {
  onSelect: (text: string) => void
}) {
  const [moreOpen, setMoreOpen] = useState(false)
  const [coords, setCoords] = useState({ top: 0, left: 0, placement: "bottom" as "top" | "bottom" })
  const buttonRef = useRef<HTMLButtonElement>(null)
  const tooltipRef = useRef<HTMLDivElement>(null)

  const updatePosition = () => {
    const button = buttonRef.current
    const tooltip = tooltipRef.current
    if (!button) return

    const rect = button.getBoundingClientRect()
    const tooltipHeight = tooltip?.offsetHeight ?? 320
    const spaceBelow = window.innerHeight - rect.bottom
    const placement =
      spaceBelow < tooltipHeight + TOOLTIP_GAP && rect.top > spaceBelow ? "top" : "bottom"

    const left = Math.min(
      Math.max(8, rect.right - TOOLTIP_WIDTH),
      window.innerWidth - TOOLTIP_WIDTH - 8
    )
    const top =
      placement === "bottom"
        ? rect.bottom + TOOLTIP_GAP
        : rect.top - tooltipHeight - TOOLTIP_GAP

    setCoords({ top, left, placement })
  }

  const toggleMore = () => {
    if (moreOpen) {
      setMoreOpen(false)
      return
    }
    updatePosition()
    setMoreOpen(true)
  }

  useLayoutEffect(() => {
    if (!moreOpen) return
    updatePosition()
  }, [moreOpen])

  useEffect(() => {
    if (!moreOpen) return

    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node
      if (buttonRef.current?.contains(target) || tooltipRef.current?.contains(target)) {
        return
      }
      setMoreOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setMoreOpen(false)
    }
    const onReposition = () => updatePosition()

    document.addEventListener("pointerdown", onPointerDown)
    document.addEventListener("keydown", onKeyDown)
    window.addEventListener("resize", onReposition)
    window.addEventListener("scroll", onReposition, true)
    return () => {
      document.removeEventListener("pointerdown", onPointerDown)
      document.removeEventListener("keydown", onKeyDown)
      window.removeEventListener("resize", onReposition)
      window.removeEventListener("scroll", onReposition, true)
    }
  }, [moreOpen])

  return (
    <div className="mt-6 flex flex-wrap items-center justify-center gap-2">
      {PRIMARY_PROMPTS.map((prompt) => (
        <PromptChip key={prompt} label={prompt} onSelect={onSelect} />
      ))}
      <button
        ref={buttonRef}
        type="button"
        aria-label="Ещё вопросы"
        aria-expanded={moreOpen}
        onClick={toggleMore}
        className={cn(
          "inline-flex size-9 items-center justify-center rounded-full border bg-background",
          "shadow-xs transition-colors hover:bg-muted",
          moreOpen && "bg-muted"
        )}
      >
        <MoreHorizontal className="size-4" />
      </button>

      {moreOpen &&
        createPortal(
          <div
            ref={tooltipRef}
            role="tooltip"
            style={{ top: coords.top, left: coords.left, width: TOOLTIP_WIDTH }}
            className="fixed z-50 rounded-xl border bg-popover p-1.5 text-popover-foreground shadow-md"
          >
            <span
              className={cn(
                "absolute right-3 size-2.5 rotate-45 border-popover bg-popover",
                coords.placement === "bottom"
                  ? "top-0 -translate-y-1/2 border-l border-t"
                  : "bottom-0 translate-y-1/2 border-r border-b"
              )}
            />
            {MORE_PROMPTS.map((prompt) => (
              <button
                key={prompt}
                type="button"
                onClick={() => {
                  setMoreOpen(false)
                  onSelect(prompt)
                }}
                className="relative w-full rounded-lg px-3 py-2 text-left text-sm hover:bg-muted"
              >
                {prompt}
              </button>
            ))}
          </div>,
          document.body
        )}
    </div>
  )
}
