import axios from "axios";
import { captureFrontendException, recordLastCorrelationId } from "../observability/sentry";

const apiClient = axios.create({
  baseURL: import.meta.env.VITE_API_URL || "http://localhost:8000",
  withCredentials: true,
  headers: {
    "Content-Type": "application/json",
  },
});

apiClient.interceptors.response.use(
  (response) => {
    const corrId = response?.headers?.["x-correlation-id"] || response?.headers?.["X-Correlation-ID"];
    if (corrId) {
      recordLastCorrelationId(corrId);
    }
    return response;
  },
  (error) => {
    const corrId =
      error?.response?.headers?.["x-correlation-id"] || error?.response?.headers?.["X-Correlation-ID"];
    if (corrId) {
      recordLastCorrelationId(corrId);
    }

    const status = error?.response?.status;
    if (error.response && status === 401) {
      sessionStorage.removeItem("is_authenticated");
      sessionStorage.removeItem("user_role");
      sessionStorage.removeItem("is_platform_admin");
      localStorage.removeItem("access_token");
      localStorage.removeItem("demo_mode");

      const currentPath = window.location.pathname;
      const requestUrl = error.config?.url || "";
      if (currentPath !== "/login" && !requestUrl.includes("/auth/login")) {
        window.location.href = "/login";
      }
    } else if (!error.response || status >= 500) {
      captureFrontendException(error, {
        correlationId: corrId,
        route: error?.config?.url,
        statusCode: status || "network_error",
      });
    }
    return Promise.reject(error);
  }
);

export default apiClient;