/**
 * Lightweight Suspense boundary fallback displayed while role-specific
 * route bundles load asynchronously (Phase 7 Step 7.6).
 */
export default function PageLoader() {
  return (
    <div
      role="status"
      aria-live="polite"
      style={{
        minHeight: "60vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        color: "#475569",
        fontFamily: "system-ui, -apple-system, sans-serif",
        fontSize: "0.95rem",
      }}
    >
      Loading workspace...
    </div>
  );
}
