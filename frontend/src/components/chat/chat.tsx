import { useEffect, useRef } from "react"
import { useChat } from "@ai-sdk/react"

import { cn } from "@/lib/utils"
import { Logo } from "@/components/logo"
import { ChatInput } from "@/components/chat/chat-input"
import { MessageParts } from "@/components/chat/message"
import { PulsingDot } from "@/components/chat/pulsing-dot"
import { QuickPrompts } from "@/components/chat/quick-prompts"
import {
  initialMessages,
  transport,
  type ChatMessage,
} from "@/lib/conversation"

function hasVisibleText(message: ChatMessage) {
  return message.parts.some(
    (part) => part.type === "text" && part.text.trim().length > 0
  )
}

export function Chat() {
  const { messages, sendMessage, status, stop } = useChat<ChatMessage>({
    messages: initialMessages,
    transport,
  })

  const scrollRef = useRef<HTMLDivElement>(null)

  const isBusy = status === "submitted" || status === "streaming"
  const lastMessage = messages.at(-1)
  const isWaitingForResponse =
    isBusy && !(lastMessage?.role === "assistant" && hasVisibleText(lastMessage))

  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    el.scrollTo({
      top: el.scrollHeight,
      behavior: isBusy ? "auto" : "smooth",
    })
  }, [messages, status, isBusy])

  return (
    <div className="flex h-full flex-col">
      <div
        ref={scrollRef}
        className="flex min-h-0 flex-1 flex-col overflow-y-auto"
      >
        <div
          className={cn(
            "mx-auto flex w-full max-w-2xl flex-col gap-6 px-4 py-6",
            messages.length === 0 && "flex-1 justify-center"
          )}
        >
          {messages.length === 0 && (
            <div className="text-center text-muted-foreground">
              <Logo variant="mark" className="mx-auto mb-4 h-12 text-foreground" />
              <p className="text-lg font-medium text-foreground">
                Привет, я MirrollaAI
              </p>
              <p className="text-sm">
                Помогу с вопросами аналитики — просто напишите, с чего начать.
              </p>
              <QuickPrompts
                onSelect={(text) => {
                  void sendMessage({ text })
                }}
              />
            </div>
          )}

          {messages.map((message) => {
            const isUser = message.role === "user"
            if (!isUser && !hasVisibleText(message)) return null
            return (
              <div
                key={message.id}
                className={cn("flex", isUser ? "justify-end" : "justify-start")}
              >
                <div
                  className={cn(
                    "text-sm",
                    isUser
                      ? "max-w-[80%] rounded-full bg-muted px-4 py-1.5 text-foreground"
                      : "w-full rounded-2xl bg-background px-4 py-2.5 text-foreground"
                  )}
                >
                  <MessageParts message={message} isUser={isUser} />
                </div>
              </div>
            )
          })}

          {isWaitingForResponse && (
            <div className="flex justify-start">
              <PulsingDot />
            </div>
          )}
        </div>
      </div>

      <ChatInput
        isBusy={isBusy}
        onStop={stop}
        onSend={({ text }) => {
          void sendMessage({ text })
        }}
      />
    </div>
  )
}
