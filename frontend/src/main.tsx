import { Component, StrictMode, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { initializeBackend } from "./lib/backendConnection";
import { Button } from "./components/ui/button";
import { Spinner } from "./components/States";
import { TooltipProvider } from "./components/ui/tooltip";
import { ApiError } from "./api/client";
import "./index.css";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: (failureCount, error) => {
        if (failureCount >= 2) return false;
        if (!(error instanceof ApiError)) return true;
        return error.status === 429 || error.status >= 500 || error.status === 0;
      },
      retryDelay: (attempt) => Math.min(1500 * 2 ** attempt, 8000),
      // 本地数据在 15s 内视为新鲜：挂载多个同源 hook 时避免重复请求
      staleTime: 15_000,
    },
  },
});

class AppErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidCatch(error: unknown) {
    console.error(error);
  }

  render() {
    if (this.state.failed) {
      return (
        <div className="flex h-screen flex-col items-center justify-center gap-2.5 text-sm text-(--color-muted)">
          <p>界面加载失败，请重启应用</p>
          <Button variant="outline" onClick={() => window.location.reload()}>
            重新加载
          </Button>
        </div>
      );
    }
    return this.props.children;
  }
}

const root = createRoot(document.getElementById("root")!);
root.render(
  <main className="flex h-screen items-center justify-center gap-2 text-sm text-(--color-muted)" role="status">
    <Spinner />
    正在启动本地服务
  </main>,
);
initializeBackend().then(() => root.render(
  <StrictMode>
    <QueryClientProvider client={queryClient}>
      <TooltipProvider delayDuration={300}>
        <BrowserRouter>
          <AppErrorBoundary>
            <App />
          </AppErrorBoundary>
        </BrowserRouter>
      </TooltipProvider>
    </QueryClientProvider>
  </StrictMode>,
)).catch(() => root.render(
  <main className="grid h-screen place-content-center gap-3">
    <p>无法连接桌面后端</p>
    <Button onClick={() => location.reload()}>重新连接</Button>
  </main>,
));
