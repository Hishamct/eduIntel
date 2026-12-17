import React from "react";
import { captureFrontendException, getLastCorrelationId } from "../observability/sentry";

/**
 * Global React ErrorBoundary (Phase 7 Step 7.3).
 * Prevents blank-screen crashes by capturing scrubbed errors to Sentry
 * and rendering a safe recovery panel with optional request reference ID.
 */
class AppErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = {
      hasError: false,
      correlationId: null,
    };
  }

  static getDerivedStateFromError() {
    return {
      hasError: true,
      correlationId: getLastCorrelationId(),
    };
  }

  componentDidCatch(error, errorInfo) {
    const corrId = getLastCorrelationId();
    captureFrontendException(error, {
      correlationId: corrId,
      componentStack: errorInfo?.componentStack,
    });
  }

  handleReload = () => {
    window.location.reload();
  };

  render() {
    if (this.state.hasError) {
      return (
        <div
          role="alert"
          style={{
            minHeight: "100vh",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            padding: "24px",
            backgroundColor: "#f8fafc",
            fontFamily: "system-ui, -apple-system, sans-serif",
          }}
        >
          <div
            style={{
              maxWidth: "460px",
              width: "100%",
              padding: "28px",
              borderRadius: "12px",
              backgroundColor: "#ffffff",
              border: "1px solid #e2e8f0",
              boxShadow: "0 4px 12px rgba(15, 23, 42, 0.08)",
            }}
          >
            <h2 style={{ margin: "0 0 8px", color: "#0f172a", fontSize: "20px" }}>
              Something went wrong
            </h2>
            <p style={{ margin: "0 0 16px", color: "#475569", fontSize: "14px", lineHeight: 1.5 }}>
              An unexpected error occurred while displaying this page. Our engineering team has been
              notified cleanly without exposing personal information.
            </p>
            {this.state.correlationId && (
              <p style={{ margin: "0 0 16px", color: "#64748b", fontSize: "12px" }}>
                Reference ID: <code>{this.state.correlationId}</code>
              </p>
            )}
            <button
              type="button"
              onClick={this.handleReload}
              style={{
                padding: "10px 16px",
                borderRadius: "8px",
                border: "none",
                backgroundColor: "#2563eb",
                color: "#ffffff",
                fontWeight: 600,
                cursor: "pointer",
              }}
            >
              Reload Page
            </button>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}

export default AppErrorBoundary;
