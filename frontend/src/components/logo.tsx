import { cn } from "@/lib/utils"
import logoMarkSvg from "@/assets/logo-mark.svg?raw"
import logoSvg from "@/assets/logo.svg?raw"

type LogoProps = {
  className?: string
  variant?: "full" | "mark"
}

export function Logo({ className, variant = "full" }: LogoProps) {
  const source = variant === "mark" ? logoMarkSvg : logoSvg
  const aspect = variant === "mark" ? "60 / 46" : "188 / 76"

  return (
    <span
      className={cn(
        "inline-block shrink-0 text-foreground [&>svg]:block [&>svg]:size-full",
        className
      )}
      style={{ aspectRatio: aspect }}
      dangerouslySetInnerHTML={{ __html: source }}
    />
  )
}
