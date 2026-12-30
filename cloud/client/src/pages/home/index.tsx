import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import dayjs from 'dayjs';
import {
  AlertCircle,
  BellOff,
  BellRing,
  ChevronRight,
  Clock,
  Eye,
  FolderGit2,
  Layers,
  Loader2,
  Pin,
  RefreshCw,
  ShieldAlert,
  Sparkles,
  Terminal,
  WifiOff,
} from 'lucide-react';
import { toast } from 'sonner';
import {
  AgentBadge,
  getAgentVisualStyle,
} from '@client/src/components/AgentBadge';
import ThemeToggle from '@client/src/components/ThemeToggle';
import { Badge } from '@client/src/components/ui/badge';
import { Button } from '@client/src/components/ui/button';
import { Skeleton } from '@client/src/components/ui/skeleton';
import {
  useBridgeOverview,
  useUpdateSessionNotify,
} from '@client/src/hooks/use-bridge';
import { getApiErrorMessage } from '@client/src/lib/api-error';
import {
  AGENT_TYPES,
  AGENT_TYPE_LABELS,
  SESSION_RUN_STATE_LABELS,
  type AgentType,
  type BridgeSessionView,
  type SessionRunState,
} from '@shared/api.interface';

function formatShortWorkspace(workspace: string): string {
  if (!workspace) {
    return '默认目录';
  }
  const normalized = workspace.replace(/^file:\/\//, '').replace(/\/+$/, '');
  const parts = normalized.split('/').filter((part: string) => part.length > 0);
  if (parts.length <= 2) {
    return normalized;
  }
  return parts.slice(-2).join('/');
}

function formatRelativeTime(iso: string): string {
  const target = dayjs(iso);
  if (!target.isValid()) {
    return '';
  }
  const diffSec = Math.max(0, dayjs().diff(target, 'second'));
  if (diffSec < 60) {
    return '刚刚';
  }
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) {
    return `${diffMin} 分钟前`;
  }
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) {
    return `${diffHour} 小时前`;
  }
  return target.format('MM-DD HH:mm');
}

function getRunStateBadgeProps(
  runState: SessionRunState,
  hasInteraction: boolean,
): { label: string; className: string; dotClassName: string } {
  if (hasInteraction || runState === 'waiting') {
    return {
      label: SESSION_RUN_STATE_LABELS.waiting,
      className: 'border-warning/35 bg-warning/15 text-warning',
      dotClassName: 'bg-warning',
    };
  }
  if (runState === 'running') {
    return {
      label: SESSION_RUN_STATE_LABELS.running,
      className: 'border-primary/35 bg-primary/12 text-primary',
      dotClassName: 'bg-primary',
    };
  }
  if (runState === 'error') {
    return {
      label: SESSION_RUN_STATE_LABELS.error,
      className: 'border-destructive/35 bg-destructive/12 text-destructive',
      dotClassName: 'bg-destructive',
    };
  }
  return {
    label: SESSION_RUN_STATE_LABELS.idle,
    className: 'border-border/80 bg-secondary/80 text-muted-foreground',
    dotClassName: 'bg-muted-foreground/50',
  };
}

const SessionListSkeleton: React.FC = () => {
  const rows: number[] = [1, 2, 3, 4];
  return (
    <div className="space-y-3" aria-label="正在加载会话列表">
      {rows.map((idx: number) => (
        <div
          key={idx}
          className="rounded-2xl border border-border/80 bg-card p-4 shadow-xs"
        >
          <div className="flex items-center justify-between gap-3">
            <Skeleton className="h-5 w-44 rounded-md" />
            <Skeleton className="h-5 w-16 rounded-full" />
          </div>
          <div className="mt-3 flex items-center gap-2">
            <Skeleton className="h-5 w-32 rounded-md" />
            <Skeleton className="h-4 w-16 rounded-md" />
          </div>
          <Skeleton className="mt-3 h-4 w-11/12 rounded-md" />
        </div>
      ))}
    </div>
  );
};

interface SessionCardProps {
  session: BridgeSessionView;
  onToggleNotify: (session: BridgeSessionView) => void;
  isNotifyUpdating: boolean;
}

const SessionCard: React.FC<SessionCardProps> = ({
  session,
  onToggleNotify,
  isNotifyUpdating,
}) => {
  const hasInteraction = session.pendingInteraction !== null;
  const isWaiting = hasInteraction || session.runState === 'waiting';
  const isRunning = session.runState === 'running';
  const badge = getRunStateBadgeProps(session.runState, hasInteraction);
  const shortWorkspace = formatShortWorkspace(session.workspace);
  const updatedLabel = formatRelativeTime(session.sourceUpdatedAt);

  const cardAccentClass = isWaiting
    ? 'border-warning/45 ring-1 ring-warning/20 hover:border-warning/70'
    : isRunning
      ? 'border-primary/40 ring-1 ring-primary/15 hover:border-primary/65'
      : 'border-border/80 hover:border-primary/35';

  return (
    <div
      className={`mobile-landscape-session-card group relative overflow-hidden rounded-2xl border bg-card p-4 shadow-xs transition-all duration-150 hover:shadow-sm ${cardAccentClass}`}
    >
      {isWaiting || isRunning ? (
        <span
          aria-hidden="true"
          className={`absolute inset-y-3 left-0 w-1 rounded-r-full ${
            isWaiting ? 'bg-warning' : 'bg-primary'
          }`}
        />
      ) : null}

      <div className="flex items-start justify-between gap-2.5">
        <div className="flex min-w-0 items-center gap-1.5">
          {session.isPinned ? (
            <Pin className="h-3.5 w-3.5 shrink-0 text-primary" />
          ) : null}
          <Link
            to="/"
            replace={false}
            state={{ sessionId: session.sessionId, fromHome: true }}
            aria-label={`打开会话 ${session.title}`}
            className="min-w-0 flex-1 after:absolute after:inset-0 after:content-['']"
          >
            <h2 className="truncate text-[15px] font-semibold tracking-tight text-foreground transition-colors group-hover:text-primary">
              {session.title}
            </h2>
          </Link>
        </div>

        <div className="pointer-events-none relative z-10 flex shrink-0 items-center gap-1.5">
          <button
            type="button"
            role="switch"
            aria-checked={session.notifyEnabled}
            aria-label={
              session.notifyEnabled
                ? `关闭 ${session.title} 的飞书 AI 提醒`
                : `开启 ${session.title} 的飞书 AI 提醒`
            }
            disabled={isNotifyUpdating}
            onClick={(e: React.MouseEvent<HTMLButtonElement>) => {
              e.preventDefault();
              e.stopPropagation();
              onToggleNotify(session);
            }}
            className={`pointer-events-auto inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-[10px] font-medium transition-all active:scale-95 disabled:opacity-50 ${
              session.notifyEnabled
                ? 'border-primary/45 bg-primary/14 text-primary shadow-2xs'
                : 'border-border/80 bg-secondary/70 text-muted-foreground hover:text-foreground'
            }`}
          >
            {session.notifyEnabled ? (
              <BellRing className="h-3 w-3 shrink-0" />
            ) : (
              <BellOff className="h-3 w-3 shrink-0" />
            )}
            <span>{session.notifyEnabled ? '提醒开' : '提醒关'}</span>
          </button>

          <Badge
            variant="outline"
            className={`pointer-events-none rounded-full px-2 py-0.5 text-[11px] font-medium ${badge.className}`}
          >
            {isRunning ? (
              <Loader2 className="mr-1 h-3 w-3 animate-spin" />
            ) : (
              <span
                className={`mr-1.5 inline-block h-1.5 w-1.5 rounded-full ${badge.dotClassName} ${
                  isWaiting ? 'animate-pulse' : ''
                }`}
              />
            )}
            {badge.label}
          </Badge>
          <ChevronRight className="pointer-events-none h-4 w-4 text-muted-foreground/70 transition-transform group-hover:translate-x-0.5 group-hover:text-foreground" />
        </div>
      </div>

      <div className="mt-2.5 flex flex-wrap items-center gap-x-2 gap-y-1.5 text-[11px] text-muted-foreground">
        <AgentBadge agentType={session.agentType} size="sm" />
        {session.capabilities?.canSendPrompt === false ? (
          <span className="inline-flex items-center gap-1 rounded-full border border-border/80 bg-secondary/70 px-1.5 py-0.5 text-[10px] leading-4 text-muted-foreground">
            <Eye className="h-2.5 w-2.5 shrink-0" />
            <span>只读</span>
          </span>
        ) : null}
        <span className="inline-flex max-w-[60%] items-center gap-1 rounded-md bg-secondary/80 px-2 py-0.5 font-mono text-secondary-foreground/90">
          <FolderGit2 className="h-3 w-3 shrink-0 text-muted-foreground" />
          <span className="truncate">{shortWorkspace}</span>
        </span>
        {updatedLabel ? (
          <span className="inline-flex items-center gap-1">
            <Clock className="h-3 w-3 shrink-0" />
            <span>{updatedLabel}</span>
          </span>
        ) : null}
        {session.stepCount > 0 ? (
          <span className="inline-flex items-center gap-1">
            <Layers className="h-3 w-3 shrink-0" />
            <span>{session.stepCount} 步</span>
          </span>
        ) : null}
      </div>

      {session.pendingInteraction ? (
        <div className="mt-3 flex items-start gap-2 rounded-xl border border-warning/30 bg-warning/10 px-3 py-2 text-xs text-warning">
          <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <p className="line-clamp-2 font-medium leading-relaxed">
            等待确认：{session.pendingInteraction.title}
          </p>
        </div>
      ) : session.lastPreview ? (
        <p className="mt-2.5 line-clamp-2 break-words text-xs leading-relaxed text-muted-foreground">
          {session.lastPreview}
        </p>
      ) : null}
    </div>
  );
};

const HomePage: React.FC = () => {
  const { data, isLoading, isFetching, isError, error, refetch } = useBridgeOverview();
  const updateNotifyMutation = useUpdateSessionNotify();
  const [pendingNotifyIds, setPendingNotifyIds] = useState<Set<string>>(() => new Set());
  const [selectedAgent, setSelectedAgent] = useState<'all' | AgentType>('all');

  const handleRefresh = () => {
    void refetch();
  };

  const handleToggleNotify = (session: BridgeSessionView) => {
    const sid = session.sessionId;
    if (pendingNotifyIds.has(sid)) {
      return;
    }
    const next = !session.notifyEnabled;
    setPendingNotifyIds((prev) => {
      const copy = new Set(prev);
      copy.add(sid);
      return copy;
    });
    updateNotifyMutation.mutate(
      { sessionId: sid, notifyEnabled: next },
      {
        onSuccess: () => {
          toast.success(
            next
              ? `已开启「${session.title}」的飞书 AI 提醒`
              : `已关闭「${session.title}」的飞书 AI 提醒`,
          );
        },
        onError: (err: unknown) => {
          toast.error(getApiErrorMessage(err, '更新提醒开关失败'));
        },
        onSettled: () => {
          setPendingNotifyIds((prev) => {
            const copy = new Set(prev);
            copy.delete(sid);
            return copy;
          });
        },
      },
    );
  };

  const host = data?.host ?? null;
  const sessions: BridgeSessionView[] = data?.sessions ?? [];
  const isOnline = Boolean(host?.online);
  const hasSharedServer = Boolean(host?.meta?.sharedServer);

  const sessionCountByAgent = new Map<AgentType, number>();
  for (const s of sessions) {
    sessionCountByAgent.set(
      s.agentType,
      (sessionCountByAgent.get(s.agentType) ?? 0) + 1,
    );
  }

  const availableAgents: AgentType[] = AGENT_TYPES.filter((agent: AgentType) => {
    const hasSession = (sessionCountByAgent.get(agent) ?? 0) > 0;
    const isReportedReady = Boolean(host?.meta?.agents?.[agent]?.ready);
    return hasSession || isReportedReady;
  });
  const showAgentFilterBar = availableAgents.length > 1;
  const effectiveAgent: 'all' | AgentType =
    selectedAgent !== 'all' && availableAgents.includes(selectedAgent)
      ? selectedAgent
      : 'all';

  const filteredSessions: BridgeSessionView[] =
    effectiveAgent === 'all'
      ? sessions
      : sessions.filter((s: BridgeSessionView) => s.agentType === effectiveAgent);

  const activeSessions: BridgeSessionView[] = filteredSessions.filter(
    (s: BridgeSessionView) =>
      s.runState === 'running' ||
      s.runState === 'waiting' ||
      s.pendingInteraction !== null,
  );
  const recentSessions: BridgeSessionView[] = filteredSessions.filter(
    (s: BridgeSessionView) =>
      s.runState !== 'running' &&
      s.runState !== 'waiting' &&
      s.pendingInteraction === null,
  );

  return (
    <div className="mobile-landscape-shell mx-auto flex min-h-dvh w-full max-w-2xl flex-col bg-background md:border-x md:border-border/70 md:shadow-md">
      <header className="mobile-landscape-header mobile-landscape-safe-x sticky top-0 z-20 border-b border-border/70 bg-background/85 px-4 py-3 backdrop-blur-md">
        <div className="flex items-center justify-between gap-2.5">
          <div className="flex min-w-0 items-center gap-3">
            <div className="mobile-landscape-hide flex h-10 w-10 shrink-0 items-center justify-center rounded-xl bg-primary/12 text-primary ring-1 ring-primary/20">
              <Sparkles className="h-5 w-5" />
            </div>
            <div className="mobile-landscape-header-title-row min-w-0">
              <h1 className="truncate text-base font-semibold tracking-tight text-foreground">
                我的AI Agent云助手
              </h1>
              <div className="mobile-landscape-header-sub mt-1 flex shrink-0 flex-wrap items-center gap-1.5 text-[11px]">
                {host ? (
                  isOnline ? (
                    <>
                      <span className="inline-flex items-center gap-1.5 rounded-full bg-success/12 px-2 py-0.5 font-medium text-success">
                        <span className="relative flex h-2 w-2">
                          <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-success opacity-60" />
                          <span className="relative inline-flex h-2 w-2 rounded-full bg-success" />
                        </span>
                        本机在线
                        {host.activeTurns > 0 ? ` · ${host.activeTurns} 运行中` : ''}
                      </span>
                      {hasSharedServer ? (
                        <span className="hidden rounded-full bg-secondary px-2 py-0.5 text-[10px] text-muted-foreground sm:inline-flex">
                          终端实时同步
                        </span>
                      ) : null}
                    </>
                  ) : (
                    <span className="inline-flex items-center gap-1 rounded-full bg-destructive/10 px-2 py-0.5 font-medium text-destructive">
                      <WifiOff className="h-3 w-3" />
                      本机离线 · 上次心跳 {formatRelativeTime(host.lastHeartbeatAt)}
                    </span>
                  )
                ) : (
                  <span className="text-muted-foreground">等待本机守护进程接入</span>
                )}
              </div>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1">
            <ThemeToggle />
            <Button
              variant="ghost"
              size="icon"
              aria-label="刷新活跃会话列表"
              data-ai-section-type="button"
              onClick={handleRefresh}
              disabled={isFetching}
              className="h-8 w-8 rounded-full text-muted-foreground hover:bg-secondary hover:text-foreground"
            >
              <RefreshCw className={isFetching ? 'h-4 w-4 animate-spin' : 'h-4 w-4'} />
            </Button>
          </div>
        </div>
      </header>

      <main className="mobile-landscape-home-main mobile-landscape-safe-x flex-1 px-4 py-4 pb-[max(1.5rem,env(safe-area-inset-bottom))]">
        {isLoading ? (
          <SessionListSkeleton />
        ) : isError ? (
          <div className="rounded-2xl border border-destructive/30 bg-destructive/5 p-6 text-center shadow-xs">
            <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-full bg-destructive/12 text-destructive">
              <AlertCircle className="h-5 w-5" />
            </div>
            <p className="mt-3 text-sm font-semibold text-foreground">
              {getApiErrorMessage(error, '无法加载本机活跃会话')}
            </p>
            <Button
              variant="outline"
              size="sm"
              className="mt-4 rounded-full px-4"
              onClick={handleRefresh}
            >
              重新加载
            </Button>
          </div>
        ) : sessions.length === 0 ? (
          <div className="rounded-2xl border border-dashed border-border bg-card p-8 text-center shadow-xs">
            <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-2xl bg-secondary text-muted-foreground">
              <Terminal className="h-6 w-6" />
            </div>
            <h2 className="mt-4 text-sm font-semibold text-foreground">
              暂无已同步的活跃 AI Agent 会话
            </h2>
            <p className="mx-auto mt-2 max-w-sm text-xs leading-relaxed text-muted-foreground">
              请确认通过已发布的线上链接打开，且本机已启动{' '}
              <span className="rounded bg-secondary px-1.5 py-0.5 font-mono text-foreground">
                session-bridge
              </span>{' '}
              守护进程，本机活跃与近期 AI Agent 会话将自动同步到这里。
            </p>
          </div>
        ) : (
          <div className="space-y-4" data-ai-section-type="card-list">
            {showAgentFilterBar ? (
              <div
                role="tablist"
                aria-label="按 AI Agent 筛选会话"
                className="flex items-center gap-1.5 overflow-x-auto pb-0.5"
              >
                <button
                  type="button"
                  role="tab"
                  aria-selected={effectiveAgent === 'all'}
                  onClick={() => setSelectedAgent('all')}
                  className={`inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full border px-3 text-[11px] font-medium transition-all active:scale-95 ${
                    effectiveAgent === 'all'
                      ? 'border-primary/45 bg-primary/14 text-primary shadow-2xs'
                      : 'border-border/80 bg-card text-muted-foreground hover:border-border hover:text-foreground'
                  }`}
                >
                  <span>全部</span>
                  <span className="text-[10px] opacity-80">{sessions.length}</span>
                </button>
                {availableAgents.map((agent: AgentType) => {
                  const isActive = effectiveAgent === agent;
                  const style = getAgentVisualStyle(agent);
                  const count = sessionCountByAgent.get(agent) ?? 0;
                  return (
                    <button
                      key={agent}
                      type="button"
                      role="tab"
                      aria-selected={isActive}
                      onClick={() => setSelectedAgent(agent)}
                      className={`inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full border px-3 text-[11px] font-medium transition-all active:scale-95 ${
                        isActive
                          ? style.activeChipClassName
                          : 'border-border/80 bg-card text-muted-foreground hover:border-border hover:text-foreground'
                      }`}
                    >
                      <span
                        aria-hidden="true"
                        className={`inline-block h-1.5 w-1.5 rounded-full ${style.dotClassName}`}
                      />
                      <span>{AGENT_TYPE_LABELS[agent]}</span>
                      <span className="text-[10px] opacity-80">{count}</span>
                    </button>
                  );
                })}
              </div>
            ) : null}

            {filteredSessions.length === 0 && effectiveAgent !== 'all' ? (
              <div className="rounded-2xl border border-dashed border-border bg-card p-6 text-center shadow-xs">
                <p className="text-xs font-medium text-muted-foreground">
                  当前暂无已同步的 {AGENT_TYPE_LABELS[effectiveAgent]} 会话
                </p>
                <Button
                  variant="outline"
                  size="sm"
                  className="mt-3 h-7 rounded-full px-3 text-xs"
                  onClick={() => setSelectedAgent('all')}
                >
                  查看全部会话
                </Button>
              </div>
            ) : null}

            {activeSessions.length > 0 ? (
              <section className="space-y-2.5">
                <div className="flex items-center justify-between px-1">
                  <div className="flex items-center gap-2 text-xs font-semibold text-foreground">
                    <span className="h-2 w-2 rounded-full bg-primary" />
                    <span>活跃中</span>
                    <span className="rounded-full bg-primary/12 px-1.5 py-0.2 text-[10px] font-medium text-primary">
                      {activeSessions.length}
                    </span>
                  </div>
                </div>
                <div className="mobile-landscape-card-grid space-y-2.5">
                  {activeSessions.map((session: BridgeSessionView) => (
                    <SessionCard
                      key={session.sessionId}
                      session={session}
                      onToggleNotify={handleToggleNotify}
                      isNotifyUpdating={pendingNotifyIds.has(session.sessionId)}
                    />
                  ))}
                </div>
              </section>
            ) : null}

            {recentSessions.length > 0 ? (
              <section className="space-y-2.5">
                <div className="flex items-center justify-between px-1">
                  <div className="flex items-center gap-2 text-xs font-semibold text-muted-foreground">
                    <span>{activeSessions.length > 0 ? '近期会话' : '活跃与近期会话'}</span>
                    <span className="rounded-full bg-secondary px-1.5 py-0.2 text-[10px] font-medium text-muted-foreground">
                      {recentSessions.length}
                    </span>
                  </div>
                </div>
                <div className="mobile-landscape-card-grid space-y-2.5">
                  {recentSessions.map((session: BridgeSessionView) => (
                    <SessionCard
                      key={session.sessionId}
                      session={session}
                      onToggleNotify={handleToggleNotify}
                      isNotifyUpdating={pendingNotifyIds.has(session.sessionId)}
                    />
                  ))}
                </div>
              </section>
            ) : null}
          </div>
        )}
      </main>

      <footer className="mobile-landscape-hide border-t border-border/60 px-4 py-3 text-center text-[11px] text-muted-foreground/80">
        {host?.hostName ? `已连接本机：${host.hostName}` : '安全直连本机 AI Agent 会话'}
      </footer>
    </div>
  );
};

export default HomePage;
