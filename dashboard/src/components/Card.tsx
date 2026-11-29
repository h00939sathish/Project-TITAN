/* Reusable glass card component — matches the GlassCard in App.tsx */
import { motion } from "framer-motion";

export function GlassCard({
  title,
  children,
  className = "",
  glow,
}: {
  title?: string;
  children: React.ReactNode;
  className?: string;
  glow?: "cyan" | "green";
}) {
  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ type: "spring", stiffness: 300, damping: 24 }}
      className={`glass p-4 ${glow ? `glow-${glow}` : ""} ${className}`}
    >
      {title && (
        <div className="flex items-center gap-2 mb-3">
          <div className="w-1 h-4 rounded-full bg-gradient-to-b from-cyan-400 to-blue-500" />
          <h3 className="text-[11px] font-semibold text-[var(--text-secondary)] uppercase tracking-[0.12em]">
            {title}
          </h3>
        </div>
      )}
      {children}
    </motion.div>
  );
}

export default GlassCard;
