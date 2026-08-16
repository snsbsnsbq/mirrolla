# Mirrolla

A chat frontend built with **React + Vite + TypeScript + Tailwind v4 + shadcn/ui**.

The conversation is streamed entirely on the client through the real
[`useChat`](https://ai-sdk.dev) lifecycle using
[`@shadcn/helpers/ai-sdk`](https://ui.shadcn.com/docs/helpers/ai-sdk) — **no
model, API route, network request, or API key required**. This lets the UI be
developed and demoed before a backend exists.

## Getting started

```bash
npm install
npm run dev
```

Open the printed URL. Press **Send** to walk through the scripted conversation,
which demonstrates streamed text, reasoning, a tool call, a structured data
part, and a source link.

## Scripts

- `npm run dev` — start the dev server
- `npm run build` — type-check and build for production
- `npm run preview` — preview the production build

## Project structure

- `src/lib/conversation.ts` — the scripted conversation, message types, and the
  local `transport()`.
- `src/components/chat/chat.tsx` — `useChat` wiring, composer, and message list.
- `src/components/chat/message.tsx` — renders every part type (text, reasoning,
  tools, data, sources).
- `src/components/ui/*` — shadcn/ui primitives.

## Adding the real backend later

The UI never changes — only the transport does. Replace the local transport in
`src/lib/conversation.ts`:

```ts
import { DefaultChatTransport } from "ai"

export const transport = new DefaultChatTransport({ api: "/api/chat" })
```

Then add a streaming `POST /api/chat` route backed by your model provider. The
same `ChatMessage` type is reused on both ends.
