import type { UIMessage } from "ai"
import { DefaultChatTransport } from "ai"

// Инструменты, которые ассистент может вызывать на backend'е.
// Типы соответствуют схемам в backend/tools.py.
export type Tools = {
  searchSales: {
    input: {
      query?: string
      source?: "ozon" | "wildberries"
      seller_article?: string
      product_name?: string
      min_rating?: number
      max_rating?: number
      limit?: number
    }
    output: {
      total?: number
      returned?: number
      sales?: Record<string, unknown>[]
      error?: string
    }
  }
}

export type DataParts = {
  plan: {
    title: string
    steps: string[]
  }
}

export type ChatMessage = UIMessage<
  { createdAt?: string },
  DataParts,
  Tools
>

// Реальный сетевой транспорт к FastAPI backend'у.
// В dev-режиме путь /api проксируется на бэкенд (см. vite.config.ts).
// Для продакшена можно задать VITE_API_URL.
const apiBase = import.meta.env.VITE_API_URL ?? ""

export const transport = new DefaultChatTransport<ChatMessage>({
  api: `${apiBase}/api/chat`,
})

// Чат начинается пустым — история приходит от пользователя и модели.
export const initialMessages: ChatMessage[] = []
