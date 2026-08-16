import React from "react"

export const PulsingDot: React.FC = () => {
  return (
    <>
      <div className="w-4 h-4 bg-foreground rounded-full animate-pulse-scale ml-2" />
      <style>
        {`
          @keyframes pulse-scale {
            0%, 100% {
              transform: scale(1);
            }
            50% {
              transform: scale(1.2);
            }
          }
          .animate-pulse-scale {
            animation: pulse-scale 1.5s infinite ease-in-out;
          }
        `}
      </style>
    </>
  )
}
