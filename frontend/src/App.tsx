import { Logo } from "@/components/logo"
import { Chat } from "@/components/chat/chat"

export default function App() {
  return (
    <div className="flex h-dvh flex-col bg-background">
      <header className="flex items-center gap-3 border-b px-4 py-3">
        <Logo className="h-10" />
      </header>
      <main className="min-h-0 flex-1">
        <Chat />
      </main>
    </div>
  )
}
