import { ArrowUp, Square } from "lucide-react"
import { useEffect, useRef, useState } from "react"

import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"

interface ChatInputProps {
  onSend: ({ text }: { text: string }) => void
  isBusy?: boolean
  onStop?: () => void
}

export function ChatInput({
  onSend,
  isBusy = false,
  onStop,
}: ChatInputProps) {
  const [message, setMessage] = useState("")
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)

  useEffect(() => {
    const textarea = textareaRef.current
    if (textarea) {
      textarea.style.height = "auto"
      textarea.style.height = `${textarea.scrollHeight}px`
    }
  }, [message])

  const handleSend = () => {
    if (message.trim() === "" || isBusy) return
    const text = message
    setMessage("")
    onSend({ text })
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault()
      handleSend()
    }
  }

  return (
    <div className="relative flex w-full flex-col items-center">
      <div className="absolute -top-8 h-8 w-full bg-gradient-to-b from-transparent to-background" />
      <div className="w-full max-w-2xl rounded-t-4xl px-4 pb-4">
        <div className="mx-auto flex w-full items-end justify-between rounded-3xl border border-sidebar-border px-1 py-1">
          <Textarea
            autoFocus
            disabled={isBusy}
            ref={textareaRef}
            value={message}
            onChange={(e) => setMessage(e.target.value)}
            onKeyDown={handleKeyDown}
            rows={1}
            placeholder="Напишите сообщение…"
            className="field-sizing-fixed max-h-32 min-h-9 resize-none overflow-y-auto border-none text-base shadow-none placeholder:text-muted-foreground focus-visible:ring-0"
          />
          <div className="flex justify-end">
            {isBusy ? (
              <Button
                size="icon"
                className="size-9 cursor-pointer rounded-full bg-primary hover:bg-primary/90"
                onClick={onStop}
                aria-label="Stop"
              >
                <Square className="size-5 text-background" />
              </Button>
            ) : (
              <Button
                size="icon"
                className="size-9 cursor-pointer rounded-full bg-primary hover:bg-primary/90"
                disabled={message.trim() === ""}
                onClick={handleSend}
                aria-label="Send"
              >
                <ArrowUp className="size-5 text-background" />
              </Button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
