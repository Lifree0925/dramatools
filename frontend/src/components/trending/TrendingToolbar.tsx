/** 热播榜工具栏：从页面顶部收进顶栏的下拉面板，控件与状态随组件独立管理。 */

import { useEffect, useRef, useState } from "react";
import {
  CheckCircle2,
  ClipboardPaste,
  Database,
  Globe2,
  Import,
  LogIn,
  RefreshCw,
  SlidersHorizontal,
} from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/States";
import {
  useClearTrendingCache,
  useRefreshTrending,
  useSetTrendingBrowser,
  useSetTrendingProxy,
  useStartLoginClipboard,
  useStartLoginImport,
  useStartLoginManual,
  useStartTrendingLogin,
  useTrendingBrowser,
  useTrendingLogin,
  useTrendingProxy,
  type TrendingBrowser,
} from "../../api/trending";
import { errorMessage } from "../../lib/format";

export function TrendingToolbar() {
  const browserQuery = useTrendingBrowser();
  const proxyQuery = useTrendingProxy();
  const loginQuery = useTrendingLogin();
  const startLogin = useStartTrendingLogin();
  const startImport = useStartLoginImport();
  const startManual = useStartLoginManual();
  const startClipboard = useStartLoginClipboard();
  const [manualOpen, setManualOpen] = useState(false);
  const [manualText, setManualText] = useState("");
  const settingsReady = browserQuery.isSuccess && proxyQuery.isSuccess;
  const refresh = useRefreshTrending();
  const setBrowser = useSetTrendingBrowser();
  const setProxy = useSetTrendingProxy();
  const clearCache = useClearTrendingCache();
  const [proxyDraft, setProxyDraft] = useState("");
  const [proxyFocused, setProxyFocused] = useState(false);
  const [proxySaved, setProxySaved] = useState(false);
  const proxyDirty = useRef(false);
  const proxySaveTask = useRef<Promise<boolean> | null>(null);
  const proxySavedTimer = useRef<number | null>(null);
  const collectingRef = useRef(false);
  const browser: TrendingBrowser = browserQuery.data?.browser ?? "system";
  const savedProxy = proxyQuery.data?.proxy;
  const loginState = loginQuery.data;
  // 各种登录流程共用后端线程槽，任一进行中其他按钮都不可点
  const loginWaiting =
    startLogin.isPending ||
    startImport.isPending ||
    startManual.isPending ||
    startClipboard.isPending ||
    loginState?.status === "waiting";
  const importWaiting =
    startImport.isPending ||
    (loginState?.status === "waiting" && loginState?.mode === "import");
  // 登录态以 Cookie 是否落盘为准；status=ok 仅表示本次流程成功
  const loggedIn = loginState?.has_cookie === true || loginState?.status === "ok";
  // 重试期间先藏起上一轮错误，避免按钮已恢复加载态却仍显示旧提示
  const loginError =
    startLogin.isPending ||
    startImport.isPending ||
    startManual.isPending ||
    startClipboard.isPending
      ? null
      : loginState?.status === "error" || loginState?.status === "timeout"
        ? loginState.message || "登录失败"
        : startLogin.isError
          ? errorMessage(startLogin.error)
          : startImport.isError
            ? errorMessage(startImport.error)
            : startManual.isError
              ? errorMessage(startManual.error)
              : startClipboard.isError
                ? errorMessage(startClipboard.error)
                : loginQuery.isError
                  ? errorMessage(loginQuery.error)
                  : null;

  // 导入成功后收起输入层，避免残留已提交的凭据文本
  useEffect(() => {
    if (startManual.isSuccess || startClipboard.isSuccess) {
      setManualOpen(false);
      setManualText("");
    }
  }, [startManual.isSuccess, startClipboard.isSuccess]);

  const collecting = refresh.isPending || setProxy.isPending;

  // 外部查询刷新时只在用户未聚焦且没有未保存修改时回填，避免打断正在输入的内容
  useEffect(() => {
    if (proxyFocused || proxyDirty.current) return;
    setProxyDraft(savedProxy ?? "");
  }, [savedProxy, proxyFocused]);

  useEffect(() => {
    return () => {
      if (proxySavedTimer.current !== null) {
        window.clearTimeout(proxySavedTimer.current);
      }
    };
  }, []);

  const flashProxySaved = () => {
    setProxySaved(true);
    if (proxySavedTimer.current !== null) {
      window.clearTimeout(proxySavedTimer.current);
    }
    proxySavedTimer.current = window.setTimeout(() => setProxySaved(false), 2000);
  };

  // 失焦与「开始采集」可能同时触发保存，复用同一请求避免重复 PUT
  const saveProxyDraft = (raw: string): Promise<boolean> => {
    const value = raw.trim();
    // PUT 成功后查询可能尚未回填，用最近一次写入的返回判断是否已持久化，避免重复保存
    const persisted = setProxy.data?.proxy ?? savedProxy ?? "";
    if (value === persisted) {
      proxyDirty.current = false;
      if (raw !== value) setProxyDraft(value);
      return Promise.resolve(true);
    }
    if (proxySaveTask.current !== null) return proxySaveTask.current;
    const task = setProxy
      .mutateAsync(value)
      .then((result) => {
        proxyDirty.current = false;
        // 后端会补全协议并规范化，用返回值回显避免输入框与已存值不一致
        setProxyDraft(result.proxy);
        flashProxySaved();
        return true;
      })
      .catch(() => false)
      .finally(() => {
        proxySaveTask.current = null;
      });
    proxySaveTask.current = task;
    return task;
  };

  const collect = async () => {
    if (!settingsReady || collectingRef.current || refresh.isPending) return;
    collectingRef.current = true;
    try {
      // 采集依赖代理设置，先确保输入框当前值已写入；保存失败时留在面板展示错误
      if (!(await saveProxyDraft(proxyDraft))) return;
      await refresh.mutateAsync();
    } catch {
      // 具体错误由下方状态提示展示
    } finally {
      collectingRef.current = false;
    }
  };

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label="热播榜工具"
          title="热播榜工具"
          className="flex size-8 items-center justify-center rounded-lg text-(--color-muted) transition-colors hover:bg-(--color-panel) hover:text-(--color-text) focus-visible:ring-2 focus-visible:ring-(--color-accent)/35 focus-visible:outline-none"
        >
          <SlidersHorizontal size={16} />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-80 p-2.5">
        <div className="flex flex-col gap-2.5">
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="浏览器"
              value={browser}
              onChange={(event) => {
                const choice = event.target.value as TrendingBrowser;
                setBrowser.mutate(choice);
              }}
              className="h-8 rounded-lg border border-input bg-(--color-surface) px-2 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25"
              disabled={!settingsReady || setBrowser.isPending || collecting}
            >
              <option value="system">默认浏览器</option>
              <option value="chrome">Chrome</option>
              <option value="edge">Edge</option>
              <option value="firefox">Firefox</option>
            </select>
            <Button
              type="button"
              variant={loggedIn ? "ghost" : "outline"}
              className="shrink-0"
              onClick={() => startImport.mutate()}
              disabled={loginWaiting || !settingsReady}
              aria-busy={importWaiting}
            >
              {importWaiting ? (
                <Spinner />
              ) : loggedIn ? (
                <CheckCircle2 />
              ) : (
                <Import />
              )}
              {importWaiting ? "导入中…" : loggedIn ? "已登录" : "导入 Chrome 登录态"}
            </Button>
          </div>

          {!loggedIn && (
            <>
              <Button
                type="button"
                variant="ghost"
                className="h-7 self-start px-2 text-[12px]"
                onClick={() => startLogin.mutate()}
                disabled={loginWaiting || !settingsReady}
                aria-busy={startLogin.isPending}
              >
                {startLogin.isPending ||
                (loginState?.status === "waiting" &&
                  loginState?.mode === "browser") ? (
                  <Spinner />
                ) : (
                  <LogIn />
                )}
                {startLogin.isPending
                  ? "启动登录…"
                  : loginState?.status === "waiting" &&
                      loginState?.mode === "browser"
                    ? "等待登录…"
                    : "在浏览器中登录"}
              </Button>
              <Button
                type="button"
                variant="ghost"
                className="h-7 self-start px-2 text-[12px]"
                onClick={() => setManualOpen((open) => !open)}
                disabled={loginWaiting || !settingsReady}
                aria-expanded={manualOpen}
              >
                <ClipboardPaste />
                从剪贴板导入
              </Button>
            </>
          )}

          {manualOpen && !loggedIn && (
            <div className="flex flex-col gap-2">
              <Button
                type="button"
                variant="outline"
                className="self-stretch"
                onClick={() => startClipboard.mutate()}
                disabled={startClipboard.isPending}
                aria-busy={startClipboard.isPending}
              >
                {startClipboard.isPending ? <Spinner /> : <ClipboardPaste />}
                {startClipboard.isPending
                  ? "导入中…"
                  : loginState?.status === "error" && !startClipboard.isPending
                    ? "重试剪贴板导入"
                    : "从剪贴板导入"}
              </Button>
              <textarea
                aria-label="请求头文本"
                rows={3}
                value={manualText}
                onChange={(event) => setManualText(event.target.value)}
                placeholder="备用：粘贴 cookie 串或含 cookie: 行的请求头"
                className="w-full rounded-lg border border-input bg-(--color-surface) p-2 text-[12px] leading-relaxed outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25"
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
              />
              <Button
                type="button"
                variant="ghost"
                className="self-end"
                onClick={() => startManual.mutate(manualText)}
                disabled={startManual.isPending || !manualText.trim()}
                aria-busy={startManual.isPending}
              >
                {startManual.isPending ? <Spinner /> : null}
                {startManual.isPending ? "导入中…" : "提交粘贴内容"}
              </Button>
            </div>
          )}

          <div className="relative">
            <Globe2 className="pointer-events-none absolute top-2 left-2 size-4 text-(--color-muted)" />
            <input
              aria-label="代理地址"
              value={proxyDraft}
              onChange={(event) => {
                proxyDirty.current = true;
                setProxySaved(false);
                setProxyDraft(event.target.value);
              }}
              onFocus={() => setProxyFocused(true)}
              onBlur={() => {
                setProxyFocused(false);
                void saveProxyDraft(proxyDraft);
              }}
              placeholder="代理地址（留空直连）"
              className={`h-8 w-full rounded-lg border bg-(--color-surface) pr-2 pl-8 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/25 ${
                proxySaved ? "border-(--color-success)" : "border-input"
              }`}
              disabled={!settingsReady || collecting}
              autoCapitalize="off"
              autoCorrect="off"
              spellCheck={false}
            />
            <span
              aria-hidden="true"
              className={`absolute top-2 right-2 text-[11px] text-(--color-success) transition-opacity duration-500 ${
                proxySaved ? "opacity-100" : "opacity-0"
              }`}
            >
              已保存
            </span>
            <span className="sr-only" aria-live="polite">
              {proxySaved ? "代理已保存" : ""}
            </span>
          </div>

          {loginError !== null && (
            <p role="alert" className="text-[11px] break-words text-(--color-danger)">
              {loginError}
            </p>
          )}

          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="outline"
              className="flex-1"
              onClick={() => void collect()}
              disabled={!settingsReady || refresh.isPending || clearCache.isPending}
            >
              {collecting ? <Spinner /> : <RefreshCw />}
              {refresh.isPending ? "正在采集…" : setProxy.isPending ? "保存代理…" : "开始采集"}
            </Button>
            <Button
              type="button"
              variant="ghost"
              onClick={() => clearCache.mutate()}
              disabled={clearCache.isPending || refresh.isPending}
            >
              {clearCache.isPending ? <Spinner /> : <Database />}
              {clearCache.isSuccess ? "缓存已清除" : "清除缓存"}
            </Button>
          </div>
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
