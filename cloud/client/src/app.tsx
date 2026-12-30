import React, { Suspense, lazy, useEffect } from 'react';
import {
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
} from 'react-router-dom';
import { isValidSessionId } from '@shared/api.interface';
import Layout from './components/Layout';
import { Skeleton } from './components/ui/skeleton';
import HomePage from './pages/home';
import NotFound from './pages/NotFound/NotFound';

const SessionPage = lazy(() => import('./pages/session'));

const PRESERVED_QUERY_KEYS = new Set<string>(['code', 'state', 'ticket']);

export interface SessionRouteState {
  sessionId?: string;
  fromHome?: boolean;
}

function extractValidSessionId(raw: unknown): string {
  if (typeof raw !== 'string') {
    return '';
  }
  let candidate = raw.trim();
  if (!candidate) {
    return '';
  }
  // 兼容 React Router 解码以及部分 WebView 二次编码的 %3A
  if (candidate.includes('%')) {
    try {
      candidate = decodeURIComponent(candidate).trim();
    } catch {
      return '';
    }
  }
  return isValidSessionId(candidate) ? candidate : '';
}

const RouteSkeletonFallback: React.FC = () => (
  <div className="mobile-landscape-shell mx-auto flex min-h-dvh w-full max-w-2xl flex-col bg-background p-4">
    <Skeleton className="h-10 w-full rounded-lg" />
    <div className="mt-4 space-y-3">
      <Skeleton className="h-16 w-4/5 rounded-xl" />
      <Skeleton className="h-24 w-full rounded-xl" />
      <Skeleton className="h-16 w-3/4 rounded-xl" />
    </div>
  </div>
);

/**
 * 固定根 URL 容器：列表与会话切换仅通过 history.state 维护，
 * 避免飞书移动端 WebView 因不同 /session/:id 或多余 query 参数在「最近使用」里重复生成同名条目。
 */
const RootWorkspace: React.FC = () => {
  const location = useLocation();
  const navigate = useNavigate();

  const state = (location.state ?? null) as SessionRouteState | null;
  const activeSessionId = extractValidSessionId(state?.sessionId);

  // 清除非鉴权类追踪 query 参数，进一步防止飞书按 query 差异重复归档
  useEffect(() => {
    if (!location.search) {
      return;
    }
    const params = new URLSearchParams(location.search);
    for (const key of params.keys()) {
      if (PRESERVED_QUERY_KEYS.has(key)) {
        return;
      }
    }
    void navigate('/', { replace: true, state });
  }, [location.search, navigate, state]);

  if (activeSessionId) {
    return (
      <Suspense fallback={<RouteSkeletonFallback />}>
        <SessionPage key={activeSessionId} sessionId={activeSessionId} />
      </Suspense>
    );
  }
  return <HomePage />;
};

/**
 * 兼容外部深度链接（如飞书 AI 提醒卡直达 /session/:sessionId）：
 * 打开对应会话的同时立即 replaceState 归并回唯一根 URL。
 */
const DeepLinkSessionRedirect: React.FC = () => {
  const params = useParams<{ sessionId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const sessionId = extractValidSessionId(params.sessionId);

  useEffect(() => {
    let preservedSearch = '';
    if (location.search) {
      const sp = new URLSearchParams(location.search);
      for (const key of sp.keys()) {
        if (PRESERVED_QUERY_KEYS.has(key)) {
          preservedSearch = location.search;
          break;
        }
      }
    }
    const target = preservedSearch ? { pathname: '/', search: preservedSearch } : '/';
    if (sessionId) {
      void navigate(target, {
        replace: true,
        state: { sessionId, fromHome: false } satisfies SessionRouteState,
      });
    } else {
      void navigate(target, { replace: true, state: null });
    }
  }, [location.search, navigate, sessionId]);

  return <RouteSkeletonFallback />;
};

const RoutesComponent: React.FC = () => {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route index element={<RootWorkspace />} />
        <Route path="session/:sessionId" element={<DeepLinkSessionRedirect />} />
      </Route>
      <Route path="*" element={<NotFound />} />
    </Routes>
  );
};

export default RoutesComponent;
