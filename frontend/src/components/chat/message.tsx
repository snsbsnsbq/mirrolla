import {
  Check,
  Loader2,
  TriangleAlert,
  Wrench,
  ListChecks,
  Link2,
} from "lucide-react"
import ReactMarkdown from "react-markdown"
import remarkGfm from "remark-gfm"

import { Badge } from "@/components/ui/badge"
import type { ChatMessage } from "@/lib/conversation"

type MessagePart = ChatMessage["parts"][number]

function Markdown({ children }: { children: string }) {
  return (
    <div className="prose-chat leading-relaxed">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ node, ...props }) => (
            <a
              {...props}
              target="_blank"
              rel="noreferrer"
              className="text-primary underline underline-offset-4"
            />
          ),
          ul: ({ node, ...props }) => (
            <ul {...props} className="my-2 list-disc space-y-1 pl-5" />
          ),
          ol: ({ node, ...props }) => (
            <ol {...props} className="my-2 list-decimal space-y-1 pl-5" />
          ),
          li: ({ node, ...props }) => <li {...props} className="pl-1" />,
          p: ({ node, ...props }) => <p {...props} className="my-2 first:mt-0 last:mb-0" />,
          h1: ({ node, ...props }) => (
            <h1 {...props} className="mb-2 mt-4 text-lg font-semibold first:mt-0" />
          ),
          h2: ({ node, ...props }) => (
            <h2 {...props} className="mb-2 mt-4 text-base font-semibold first:mt-0" />
          ),
          h3: ({ node, ...props }) => (
            <h3 {...props} className="mb-2 mt-3 text-sm font-semibold first:mt-0" />
          ),
          strong: ({ node, ...props }) => <strong {...props} className="font-semibold" />,
          code: ({ node, ...props }) => (
            <code
              {...props}
              className="rounded bg-muted px-1.5 py-0.5 font-mono text-[0.85em]"
            />
          ),
          pre: ({ node, ...props }) => (
            <pre
              {...props}
              className="my-2 overflow-x-auto rounded-lg bg-muted p-3 text-xs [&>code]:bg-transparent [&>code]:p-0"
            />
          ),
          blockquote: ({ node, ...props }) => (
            <blockquote
              {...props}
              className="my-2 border-l-2 border-border pl-3 text-muted-foreground"
            />
          ),
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  )
}

function ToolPart({ part }: { part: Extract<MessagePart, { type: `tool-${string}` }> }) {
  const name = part.type.replace(/^tool-/, "")
  const state = part.state

  const status = (() => {
    switch (state) {
      case "input-streaming":
      case "input-available":
        return { icon: <Loader2 className="size-3.5 animate-spin" />, label: "Running", variant: "secondary" as const }
      case "output-available":
        return { icon: <Check className="size-3.5" />, label: "Done", variant: "default" as const }
      case "output-error":
        return { icon: <TriangleAlert className="size-3.5" />, label: "Error", variant: "destructive" as const }
      default:
        return { icon: <Wrench className="size-3.5" />, label: state, variant: "secondary" as const }
    }
  })()

  return (
    <div className="rounded-lg border bg-card text-sm">
      <div className="flex items-center gap-2 px-3 py-2">
        <Wrench className="size-4 text-muted-foreground" />
        <span className="font-mono font-medium">{name}</span>
        <Badge variant={status.variant} className="ml-auto">
          {status.icon}
          {status.label}
        </Badge>
      </div>
      {"input" in part && part.input != null && (
        <div className="border-t px-3 py-2">
          <div className="mb-1 text-xs font-medium text-muted-foreground">Input</div>
          <pre className="overflow-x-auto text-xs">
            {JSON.stringify(part.input, null, 2)}
          </pre>
        </div>
      )}
      {state === "output-available" && (
        <div className="border-t px-3 py-2">
          <div className="mb-1 text-xs font-medium text-muted-foreground">Output</div>
          <pre className="overflow-x-auto text-xs">
            {JSON.stringify(part.output, null, 2)}
          </pre>
        </div>
      )}
      {state === "output-error" && (
        <div className="border-t px-3 py-2 text-destructive text-xs">
          {part.errorText}
        </div>
      )}
    </div>
  )
}

function PlanPart({ data }: { data: { title: string; steps: string[] } }) {
  return (
    <div className="rounded-lg border bg-card text-sm">
      <div className="flex items-center gap-2 px-3 py-2 font-medium">
        <ListChecks className="size-4 text-muted-foreground" />
        {data.title}
      </div>
      <ol className="border-t px-3 py-2 space-y-1.5">
        {data.steps.map((step, i) => (
          <li key={i} className="flex gap-2">
            <span className="text-muted-foreground tabular-nums">{i + 1}.</span>
            <span>{step}</span>
          </li>
        ))}
      </ol>
    </div>
  )
}

export function MessageParts({
  message,
  isUser = false,
}: {
  message: ChatMessage
  isUser?: boolean
}) {
  return (
    <div className="flex flex-col gap-2">
      {message.parts.map((part, index) => {
        if (part.type === "text") {
          if (isUser) {
            return (
              <div key={index} className="whitespace-pre-wrap leading-relaxed">
                {part.text}
              </div>
            )
          }
          return <Markdown key={index}>{part.text}</Markdown>
        }

        if (part.type === "reasoning") {
          return null
        }

        if (part.type.startsWith("tool-")) {
          return (
            <ToolPart
              key={index}
              part={part as Extract<MessagePart, { type: `tool-${string}` }>}
            />
          )
        }

        if (part.type === "data-plan") {
          return <PlanPart key={index} data={part.data} />
        }

        if (part.type === "source-url") {
          return (
            <a
              key={index}
              href={part.url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground underline underline-offset-4"
            >
              <Link2 className="size-3.5" />
              {part.title ?? part.url}
            </a>
          )
        }

        return null
      })}
    </div>
  )
}
