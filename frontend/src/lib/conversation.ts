import type { UIMessage } from "ai"
import { DefaultChatTransport } from "ai"

// Инструменты, которые ассистент может вызывать на backend'е.
// Типы соответствуют схемам в backend/tools.py.
export type Tools = {
  searchReviews: {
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
      reviews?: Record<string, unknown>[]
      error?: string
    }
  }
  ProductSales: {
    input: {
      codes: string[]
      dateStart?: string
      dateEnd?: string
      limit?: number
    }
    output: Record<string, unknown>
  }
  explainSalesDrop: {
    input: {
      code: string
      dateStart?: string
      dateEnd?: string
      compareDateStart?: string
      compareDateEnd?: string
    }
    output: Record<string, unknown>
  }
  lowStockProducts: {
    input: {
      window_days?: number
      threshold_days?: number
      limit?: number
    }
    output: Record<string, unknown>
  }
  productionOrder: {
    input: {
      window_days?: number
      lead_time_days?: number
      target_cover_days?: number
      limit?: number
    }
    output: Record<string, unknown>
  }
  marketOutperformers: {
    input: {
      window_days?: number
      min_alpha?: number
      min_units?: number
      limit?: number
    }
    output: Record<string, unknown>
  }
  reviewsNeedingReply: {
    input: {
      window_days?: number
      max_rating?: number
      limit?: number
    }
    output: Record<string, unknown>
  }
  priceChangeCandidates: {
    input: {
      window_days?: number
      limit?: number
    }
    output: Record<string, unknown>
  }
  managerAnalyticsReport: {
    input: {
      window_days?: number
      limit?: number
      min_reviews?: number
      critical_days?: number
      negative_min?: number
    }
    output: Record<string, unknown>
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
