import React, { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { toast } from 'sonner';
import {
  AlertCircle,
  ArrowDown,
  ArrowLeft,
  BellOff,
  BellRing,
  Check,
  CheckSquare,
  Clock,
  Code2,
  Eye,
  FolderGit2,
  Loader2,
  Pencil,
  RefreshCw,
  Send,
  ShieldAlert,
  Square,
  Trash2,
  WifiOff,
  X,
} from 'lucide-react';
import { AgentBadge } from '@client/src/components/AgentBadge';
import ThemeToggle from '@client/src/components/ThemeToggle';
import { Badge } from '@client/src/components/ui/badge';
import { Button } from '@client/src/components/ui/button';
import { Skeleton } from '@client/src/components/ui/skeleton';
import { Textarea } from '@client/src/components/ui/textarea';
import {
  useBridgeSession,
  useCancelPendingCommand,
  useCancelTurn,
  useRefreshSession,
  useRespondInteraction,
  useSendPrompt,
  useUpdatePendingCommand,
  useUpdateSessionNotify,
} from '@client/src/hooks/use-bridge';
import { getApiErrorMessage } from '@client/src/lib/api-error';
import {
  AGENT_TYPE_LABELS,
  EXEC_MODES,
  EXEC_MODE_LABELS,
  SESSION_RUN_STATE_LABELS,
  type BridgeCommandView,
  type BridgeMessageView,
  type ExecMode,
  type InteractionOption,
} from '@shared/api.interface';
import MessageBubble from './MessageBubble';

function formatWorkspaceTail(workspace: string): string {
  if (!workspace) {
    return '默认目录';
  }
  const clean = workspace.replace(/^file:\/\//, '').replace(/\/+$/, '');
  const parts = clean.split('/').filter((p: string) => p.length > 0);
  return parts.length <= 2 ? clean : parts.slice(-2).join('/');
}

function isCoarsePointerDevice(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return false;
  }
  return window.matchMedia('(pointer: coarse)').matches;
}

const SessionDetailSkeleton: React.FC = () => {
  return (
    <div className="mx-auto flex min-h-dvh w-full max-w-2xl flex-col bg-background md:border-x md:border-border/70">
      <div className="border-b border-border/70 px-4 py-3">
        <div className="flex items-center gap-3">
          <Skeleton className="h-8 w-8 rounded-full" />
          <div className="flex-1 space-y-1.5">
            <Skeleton className="h-4 w-40 rounded-md" />
            <Skeleton className="h-3.5 w-28 rounded-md" />
          </div>
          <Skeleton className="h-7 w-16 rounded-full" />
        </div>
      </div>
      <div className="flex-1 space-y-4 p-4">
        <div className="flex justify-end">
          <Skeleton className="h-12 w-3/4 rounded-[20px]" />
        </div>
        <Skeleton className="h-32 w-11/12 rounded-[20px]" />
        <div className="flex justify-end">
          <Skeleton className="h-10 w-2/3 rounded-[20px]" />
        </div>
        <Skeleton className="h-24 w-11/12 rounded-[20px]" />
      </div>
    </div>
  );
};

export interface SessionPageProps {
  sessionId?: string;
}

function decodeRouteSessionId(raw: string | undefined): string {
  if (!raw) {
    return '';
  }
  const trimmed = raw.trim();
  if (!trimmed.includes('%')) {
    return trimmed;
  }
  try {
    return decodeURIComponent(trimmed).trim();
  } catch {
    return trimmed;
  }
}

const SessionPage: React.FC<SessionPageProps> = ({ sessionId: sessionIdProp }) => {
  const params = useParams<{ sessionId: string }>();
  const location = useLocation();
  const navigate = useNavigate();
  const sessionId = decodeRouteSessionId(sessionIdProp ?? params.sessionId);
  const navState = (location.state ?? null) as { fromHome?: boolean } | null;

  const handleBackToList = () => {
    const historyIdx =
      typeof window !== 'undefined'
        ? (window.history.state as { idx?: unknown } | null)?.idx
        : undefined;
    if (navState?.fromHome && typeof historyIdx === 'number' && historyIdx > 0) {
      void navigate(-1);
      return;
    }
    void navigate('/', { replace: true, state: null });
  };

  const [inputText, setInputText] = useState<string>('');
  const [execMode, setExecMode] = useState<ExecMode>('accept-edits');
  const [showScrollBottom, setShowScrollBottom] = useState<boolean>(false);
  const [submittedRequestId, setSubmittedRequestId] = useState<string | null>(null);
  const [questionReplyText, setQuestionReplyText] = useState<string>('');
  const [selectedMultiOptionIds, setSelectedMultiOptionIds] = useState<string[]>([]);
  const [editingCommandId, setEditingCommandId] = useState<string | null>(null);
  const [editingText, setEditingText] = useState<string>('');
  const [editingMode, setEditingMode] = useState<ExecMode>('accept-edits');
  const [cancelingCommandId, setCancelingCommandId] = useState<string | null>(null);

  const listRef = useRef<HTMLDivElement | null>(null);
  const stickToBottomRef = useRef<boolean>(true);
  const autoRefreshKeyRef = useRef<string>('');
  const shownFailedIdsRef = useRef<Set<string>>(new Set<string>());
  const localEditExitRef = useRef<string | null>(null);

  const { data, isLoading, isError, error, refetch } = useBridgeSession(sessionId);
  const sendPromptMutation = useSendPrompt(sessionId);
  const updatePendingMutation = useUpdatePendingCommand(sessionId);
  const cancelPendingMutation = useCancelPendingCommand(sessionId);
  const cancelTurnMutation = useCancelTurn(sessionId);
  const refreshSessionMutation = useRefreshSession(sessionId);
  const respondMutation = useRespondInteraction(sessionId);
  const updateNotifyMutation = useUpdateSessionNotify();

  const messages: BridgeMessageView[] = data?.messages ?? [];
  const pendingCommands: BridgeCommandView[] = data?.pendingCommands ?? [];
  const recentFailedCommands: BridgeCommandView[] = data?.recentFailedCommands ?? [];
  const streamingDraft = data?.session.streamingDraft ?? null;
  const pendingInteraction = data?.session.pendingInteraction ?? null;
  const capabilities = data?.session.capabilities ?? null;
  const canSendPrompt = capabilities ? capabilities.canSendPrompt !== false : true;
  const canCancel = capabilities ? capabilities.canCancel !== false : true;
  const supportedModes: ExecMode[] =
    capabilities &&
    Array.isArray(capabilities.supportedModes) &&
    capabilities.supportedModes.length > 0
      ? capabilities.supportedModes
      : [...EXEC_MODES];
  const effectiveExecMode: ExecMode = supportedModes.includes(execMode)
    ? execMode
    : supportedModes[0];
  const isHostOnline = Boolean(data?.host?.online);

  const lastStepIndex = messages.length > 0 ? messages[messages.length - 1].stepIndex : -1;
  const lastMsgLen = messages.length > 0 ? messages[messages.length - 1].contentMd.length : 0;

  // 首次打开或本机有新步数且尚未同步时，由客户端显式发起一次 POST /refresh，保持 GET 纯只读
  useEffect(() => {
    if (!data || !isHostOnline) {
      return;
    }
    const hasActiveLoad = data.pendingCommands.some(
      (cmd: BridgeCommandView) => cmd.cmdType === 'load_recent',
    );
    const needsSync =
      (data.session.stepCount > 0 &&
        (data.messages.length === 0 ||
          data.session.lastSyncedStep < data.session.stepCount - 1)) ||
      (data.session.stepCount === 0 &&
        (data.messages.length === 0 && data.session.lastSyncedStep < 0));

    if (!needsSync || hasActiveLoad || refreshSessionMutation.isPending) {
      return;
    }
    const syncKey =
      data.session.stepCount > 0
        ? `${sessionId}:${data.session.stepCount}:${data.session.lastSyncedStep}`
        : `${sessionId}:0:${data.session.lastSyncedStep}:${data.session.sourceUpdatedAt}`;
    if (autoRefreshKeyRef.current === syncKey) {
      return;
    }
    autoRefreshKeyRef.current = syncKey;
    refreshSessionMutation.mutate(undefined, {
      onError: () => {
        // 允许后续手动重试，不弹干扰性 toast
      },
    });
  }, [data, isHostOnline, refreshSessionMutation, sessionId]);

  // 后台异步指令失败时及时向用户弹出提示（按 commandId 去重），并在交互确认失败时解锁卡片允许重试
  useEffect(() => {
    for (const failed of recentFailedCommands) {
      if (shownFailedIdsRef.current.has(failed.id)) {
        continue;
      }
      shownFailedIdsRef.current.add(failed.id);
      if (failed.cmdType === 'load_recent') {
        continue;
      }
      if (failed.cmdType === 'respond_interaction' && failed.payload.requestId) {
        const failedReqId = failed.payload.requestId;
        setSubmittedRequestId((prev: string | null) =>
          prev === failedReqId ? null : prev,
        );
      }
      const reason = failed.errorMsg || '本机执行该指令失败';
      toast.error(reason);
    }
  }, [recentFailedCommands]);

  // 仅当交互卡片的 requestId 真正变化或消失时重置本地状态，避免 900ms 轮询清空用户输入
  const activeInteractionId = pendingInteraction?.requestId ?? null;
  useEffect(() => {
    setSubmittedRequestId(null);
    setSelectedMultiOptionIds([]);
    setQuestionReplyText('');
  }, [activeInteractionId]);

  // 如果正在编辑的排队指令已被本机认领或撤回，自动退出编辑态避免脏提交
  useEffect(() => {
    if (!editingCommandId) {
      return;
    }
    const stillPending = pendingCommands.some(
      (cmd: BridgeCommandView) =>
        cmd.id === editingCommandId && cmd.status === 'pending',
    );
    if (!stillPending) {
      if (localEditExitRef.current !== editingCommandId) {
        toast.info('该排队指令已被本机认领或过期，已退出编辑');
      }
      localEditExitRef.current = null;
      setEditingCommandId(null);
      setEditingText('');
    }
  }, [editingCommandId, pendingCommands]);

  // 内容增长或新气泡/交互卡出现时自动滚底
  useEffect(() => {
    const el = listRef.current;
    if (!el || !stickToBottomRef.current) {
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [
    messages.length,
    lastStepIndex,
    lastMsgLen,
    pendingCommands.length,
    streamingDraft?.contentMd.length,
    Boolean(pendingInteraction),
  ]);

  // 飞书手机端软键盘弹出缩减可视高度时保持底部可见
  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) {
      return;
    }
    const onResize = () => {
      const el = listRef.current;
      if (el && stickToBottomRef.current) {
        el.scrollTop = el.scrollHeight;
      }
    };
    vv.addEventListener('resize', onResize);
    return () => vv.removeEventListener('resize', onResize);
  }, []);

  const handleScroll = () => {
    const el = listRef.current;
    if (!el) {
      return;
    }
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const isNearBottom = distFromBottom < 80;
    stickToBottomRef.current = isNearBottom;
    setShowScrollBottom(!isNearBottom);
  };

  const scrollToBottom = () => {
    const el = listRef.current;
    if (!el) {
      return;
    }
    stickToBottomRef.current = true;
    setShowScrollBottom(false);
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
  };

  const handleSend = () => {
    const trimmed = inputText.trim();
    if (!canSendPrompt || !trimmed || sendPromptMutation.isPending) {
      return;
    }
    sendPromptMutation.mutate(
      { text: trimmed, mode: effectiveExecMode },
      {
        onSuccess: () => {
          setInputText('');
          stickToBottomRef.current = true;
          toast.success('指令已发送到本机');
        },
        onError: (err: unknown) => {
          toast.error(getApiErrorMessage(err, '发送指令失败'));
        },
      },
    );
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (isCoarsePointerDevice()) {
      return;
    }
    if (
      e.key === 'Enter' &&
      !e.shiftKey &&
      !e.nativeEvent.isComposing &&
      e.keyCode !== 229
    ) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleStartEditPending = (cmd: BridgeCommandView) => {
    localEditExitRef.current = null;
    setEditingCommandId(cmd.id);
    setEditingText(cmd.payload.text ?? '');
    const cmdMode = cmd.payload.mode;
    setEditingMode(
      cmdMode && supportedModes.includes(cmdMode) ? cmdMode : supportedModes[0],
    );
  };

  const handleSaveEditPending = () => {
    if (!editingCommandId || updatePendingMutation.isPending) {
      return;
    }
    const trimmed = editingText.trim();
    if (!trimmed) {
      toast.error('指令内容不能为空');
      return;
    }
    const targetId = editingCommandId;
    updatePendingMutation.mutate(
      {
        commandId: targetId,
        payload: { text: trimmed, mode: editingMode },
      },
      {
        onSuccess: () => {
          localEditExitRef.current = targetId;
          setEditingCommandId(null);
          setEditingText('');
          toast.success('已更新排队中的指令');
        },
        onError: (err: unknown) => {
          toast.error(getApiErrorMessage(err, '修改排队指令失败'));
        },
      },
    );
  };

  const handleWithdrawPending = (commandId: string) => {
    if (cancelPendingMutation.isPending) {
      return;
    }
    setCancelingCommandId(commandId);
    cancelPendingMutation.mutate(commandId, {
      onSuccess: () => {
        if (editingCommandId === commandId) {
          localEditExitRef.current = commandId;
          setEditingCommandId(null);
          setEditingText('');
        }
        toast.success('已撤回排队指令');
      },
      onError: (err: unknown) => {
        toast.error(getApiErrorMessage(err, '撤回排队指令失败'));
      },
      onSettled: () => {
        setCancelingCommandId((prev: string | null) =>
          prev === commandId ? null : prev,
        );
      },
    });
  };

  const handleCancel = () => {
    cancelTurnMutation.mutate(undefined, {
      onSuccess: () => {
        toast.info('已向本机发送停止请求');
      },
      onError: (err: unknown) => {
        toast.error(getApiErrorMessage(err, '发送停止请求失败'));
      },
    });
  };

  const handleManualSync = () => {
    refreshSessionMutation.mutate(undefined, {
      onSuccess: () => {
        toast.success('已请求本机同步最新记录');
      },
      onError: (err: unknown) => {
        toast.error(getApiErrorMessage(err, '请求同步失败'));
      },
    });
  };

  const handleInteractionSubmit = (
    requestId: string,
    payload: { optionId?: string; optionIds?: string[]; text?: string },
  ) => {
    setSubmittedRequestId(requestId);
    respondMutation.mutate(
      { requestId, ...payload },
      {
        onSuccess: () => {
          setSelectedMultiOptionIds([]);
          setQuestionReplyText('');
          toast.success('已提交确认结果，等待本机响应');
        },
        onError: (err: unknown) => {
          setSubmittedRequestId((prev: string | null) =>
            prev === requestId ? null : prev,
          );
          toast.error(getApiErrorMessage(err, '提交确认失败'));
        },
      },
    );
  };

  const toggleMultiOption = (optId: string) => {
    setSelectedMultiOptionIds((prev: string[]) =>
      prev.includes(optId)
        ? prev.filter((id: string) => id !== optId)
        : [...prev, optId],
    );
  };

  if (isLoading) {
    return <SessionDetailSkeleton />;
  }

  if (isError || !data) {
    return (
      <div className="mx-auto flex min-h-dvh w-full max-w-2xl flex-col bg-background p-4 md:border-x md:border-border/70">
        <div className="mb-4 flex items-center justify-between">
          <Button
            variant="ghost"
            size="sm"
            onClick={handleBackToList}
            className="rounded-full"
          >
            <ArrowLeft className="h-4 w-4" />
            返回会话列表
          </Button>
          <ThemeToggle />
        </div>
        <div className="rounded-2xl border border-destructive/30 bg-destructive/5 p-6 text-center shadow-xs">
          <div className="mx-auto flex h-11 w-11 items-center justify-center rounded-full bg-destructive/12 text-destructive">
            <AlertCircle className="h-5 w-5" />
          </div>
          <p className="mt-3 text-sm font-semibold text-foreground">
            {getApiErrorMessage(error, '无法加载该会话')}
          </p>
          <Button
            variant="outline"
            size="sm"
            className="mt-4 rounded-full px-4"
            onClick={() => void refetch()}
          >
            重试
          </Button>
        </div>
      </div>
    );
  }

  const { session } = data;
  const isRunning = session.runState === 'running' || streamingDraft !== null;
  const isLoadingRecent = pendingCommands.some(
    (cmd: BridgeCommandView) => cmd.cmdType === 'load_recent',
  );

  // 过滤已在 streamingDraft 或近期 canonical messages 中展示的 pending send_prompt，防倒序与双气泡
  const recentUserTexts = new Set<string>(
    messages
      .slice(-4)
      .filter((m: BridgeMessageView) => m.role === 'user')
      .map((m: BridgeMessageView) => m.contentMd.trim()),
  );
  const visiblePendingPrompts: BridgeCommandView[] = pendingCommands.filter(
    (cmd: BridgeCommandView) => {
      if (cmd.cmdType !== 'send_prompt') {
        return false;
      }
      if (streamingDraft?.commandId && cmd.id === streamingDraft.commandId) {
        return false;
      }
      const txt = (cmd.payload.text ?? '').trim();
      if (cmd.status === 'running' && txt && recentUserTexts.has(txt)) {
        return false;
      }
      return true;
    },
  );
  const pendingEditableIds: string[] = visiblePendingPrompts
    .filter((cmd: BridgeCommandView) => cmd.status === 'pending')
    .map((cmd: BridgeCommandView) => cmd.id);

  const showDraftPromptBubble = Boolean(
    streamingDraft?.promptText &&
      !recentUserTexts.has(streamingDraft.promptText.trim()),
  );

  const interactionOptions: InteractionOption[] = Array.isArray(
    pendingInteraction?.options,
  )
    ? pendingInteraction.options
    : [];
  const isMultiSelectInteraction = Boolean(pendingInteraction?.multiSelect);
  const selectableInteractionOptions = interactionOptions.filter(
    (opt: InteractionOption) => opt.id !== 'cancel',
  );
  const cancelInteractionOption =
    interactionOptions.find((opt: InteractionOption) => opt.id === 'cancel') ?? null;
  const showInteractionFreeText = Boolean(
    pendingInteraction &&
      (pendingInteraction.allowFreeText === true ||
        (pendingInteraction.kind === 'question' &&
          selectableInteractionOptions.length === 0)),
  );
  const isInteractionSubmitted = Boolean(
    pendingInteraction &&
      (submittedRequestId === pendingInteraction.requestId ||
        pendingCommands.some(
          (cmd: BridgeCommandView) =>
            cmd.cmdType === 'respond_interaction' &&
            cmd.payload.requestId === pendingInteraction.requestId,
        )),
  );

  const hasRemoteManagedWork =
    streamingDraft !== null ||
    pendingCommands.some(
      (cmd: BridgeCommandView) =>
        cmd.cmdType === 'send_prompt' &&
        (cmd.status === 'claimed' || cmd.status === 'running'),
    );
  const showStopButton = isHostOnline && canCancel && hasRemoteManagedWork;

  const handleToggleNotify = () => {
    if (!data?.session) {
      return;
    }
    const next = !data.session.notifyEnabled;
    updateNotifyMutation.mutate(
      { sessionId, notifyEnabled: next },
      {
        onSuccess: () => {
          toast.success(
            next
              ? '已开启当前会话 AI 提醒（审批 / 待决策立即推送，长耗时与异常自动提醒）'
              : '已关闭当前会话 AI 提醒',
          );
        },
        onError: (err: unknown) => {
          toast.error(getApiErrorMessage(err, '更新提醒开关失败'));
        },
      },
    );
  };

  return (
    <div className="mobile-landscape-shell mx-auto flex h-dvh w-full max-w-2xl flex-col bg-background md:border-x md:border-border/70 md:shadow-md">
      <header className="mobile-landscape-header mobile-landscape-safe-x shrink-0 border-b border-border/70 bg-background/85 px-3 py-2.5 backdrop-blur-md">
        <div className="flex items-center justify-between gap-2">
          <div className="flex min-w-0 items-center gap-2">
            <Button
              variant="ghost"
              size="icon"
              onClick={handleBackToList}
              aria-label="返回会话列表"
              className="h-8 w-8 shrink-0 rounded-full text-muted-foreground hover:bg-secondary hover:text-foreground"
            >
              <ArrowLeft className="h-4 w-4" />
            </Button>
            <div className="mobile-landscape-header-title-row min-w-0">
              <h1 className="truncate text-[15px] font-semibold tracking-tight text-foreground">
                {session.title}
              </h1>
              <div className="mobile-landscape-header-sub mt-0.5 flex shrink-0 flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                <AgentBadge agentType={session.agentType} size="xs" />
                <span className="mobile-landscape-hide inline-flex max-w-[160px] items-center gap-1 rounded-md bg-secondary/80 px-1.5 py-0.5 font-mono text-[10px] text-secondary-foreground/90">
                  <FolderGit2 className="h-2.5 w-2.5 shrink-0 text-muted-foreground" />
                  <span className="truncate">{formatWorkspaceTail(session.workspace)}</span>
                </span>
                <Badge
                  variant="outline"
                  className={
                    pendingInteraction || session.runState === 'waiting'
                      ? 'rounded-full border-warning/35 bg-warning/15 px-2 py-0 text-[10px] font-medium text-warning'
                      : isRunning
                        ? 'rounded-full border-primary/35 bg-primary/12 px-2 py-0 text-[10px] font-medium text-primary'
                        : 'rounded-full border-border/70 bg-secondary/70 px-2 py-0 text-[10px] text-muted-foreground'
                  }
                >
                  {isRunning ? <Loader2 className="mr-1 h-2.5 w-2.5 animate-spin" /> : null}
                  {pendingInteraction
                    ? SESSION_RUN_STATE_LABELS.waiting
                    : SESSION_RUN_STATE_LABELS[session.runState]}
                </Badge>
              </div>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              role="switch"
              aria-checked={session.notifyEnabled}
              aria-label={
                session.notifyEnabled ? '关闭当前会话 AI 提醒' : '开启当前会话 AI 提醒'
              }
              disabled={updateNotifyMutation.isPending}
              onClick={handleToggleNotify}
              className={`inline-flex h-7 items-center gap-1 rounded-full border px-2 text-[11px] font-medium transition-all active:scale-95 disabled:opacity-50 min-[400px]:px-2.5 ${
                session.notifyEnabled
                  ? 'border-primary/45 bg-primary/14 text-primary shadow-2xs'
                  : 'border-border/80 bg-secondary/70 text-muted-foreground hover:text-foreground'
              }`}
            >
              {session.notifyEnabled ? (
                <BellRing className="h-3.5 w-3.5 shrink-0" />
              ) : (
                <BellOff className="h-3.5 w-3.5 shrink-0" />
              )}
              <span className="hidden min-[400px]:inline">
                {session.notifyEnabled ? '提醒开' : '提醒关'}
              </span>
            </button>
            {showStopButton ? (
              <Button
                variant="destructive"
                size="sm"
                onClick={handleCancel}
                disabled={cancelTurnMutation.isPending}
                data-ai-section-type="button"
                className="h-8 rounded-full px-3 text-xs font-medium shadow-xs"
              >
                <Square className="h-3 w-3 fill-current" />
                停止
              </Button>
            ) : null}
            <ThemeToggle />
            <Button
              variant="ghost"
              size="icon"
              aria-label="从本机同步最新记录"
              onClick={handleManualSync}
              disabled={!isHostOnline || refreshSessionMutation.isPending}
              className="h-8 w-8 rounded-full text-muted-foreground hover:bg-secondary hover:text-foreground"
            >
              <RefreshCw
                className={
                  refreshSessionMutation.isPending || isLoadingRecent
                    ? 'h-4 w-4 animate-spin'
                    : 'h-4 w-4'
                }
              />
            </Button>
          </div>
        </div>
      </header>

      <div className="relative flex min-h-0 flex-1 flex-col">
        <div
          ref={listRef}
          onScroll={handleScroll}
          className="mobile-landscape-chat-list mobile-landscape-safe-x flex-1 space-y-4 overflow-x-hidden overflow-y-auto px-3.5 py-4"
        >
          {messages.length === 0 && !streamingDraft ? (
            <div className="rounded-2xl border border-dashed border-border bg-card p-7 text-center text-xs text-muted-foreground shadow-xs">
              {isLoadingRecent ? (
                <div className="space-y-3">
                  <Skeleton className="mx-auto h-4 w-40 rounded-md" />
                  <Skeleton className="h-16 w-full rounded-xl" />
                  <Skeleton className="h-16 w-full rounded-xl" />
                </div>
              ) : (
                <p>
                  {canSendPrompt
                    ? '暂无已同步的消息记录，点击右上角刷新或直接输入指令开始对话。'
                    : '暂无已同步的消息记录，点击右上角刷新同步最新记录。'}
                </p>
              )}
            </div>
          ) : (
            messages.map((msg: BridgeMessageView) => (
              <MessageBubble key={`${msg.sessionId}-${msg.stepIndex}`} message={msg} />
            ))
          )}

          {streamingDraft ? (
            <div className="space-y-3.5">
              {showDraftPromptBubble && streamingDraft.promptText ? (
                <MessageBubble
                  message={{
                    id: `draft-user-${streamingDraft.commandId ?? 'live'}`,
                    sessionId,
                    stepIndex: -1,
                    role: 'user',
                    status: 'done',
                    origin: 'mobile',
                    contentMd: streamingDraft.promptText,
                    tools: [],
                    truncated: false,
                    sourceCreatedAt: streamingDraft.updatedAt,
                  }}
                />
              ) : null}
              <MessageBubble
                message={{
                  id: `draft-assistant-${streamingDraft.commandId ?? 'live'}`,
                  sessionId,
                  stepIndex: -2,
                  role: 'assistant',
                  status: streamingDraft.status,
                  origin: 'local',
                  contentMd: streamingDraft.contentMd,
                  tools: streamingDraft.tools,
                  truncated: false,
                  sourceCreatedAt: streamingDraft.updatedAt,
                }}
              />
            </div>
          ) : null}

          {visiblePendingPrompts.length > 0 ? (
            <div className="space-y-2.5">
              {visiblePendingPrompts.map((cmd: BridgeCommandView) => {
                const isPendingEditable = cmd.status === 'pending';
                const pendingRank = pendingEditableIds.indexOf(cmd.id);
                const isEditingThis = editingCommandId === cmd.id;
                const isCancelingThis = cancelingCommandId === cmd.id;
                const cmdMode = cmd.payload.mode;
                return (
                  <div key={cmd.id} className="flex flex-col items-end">
                    <div className="w-full max-w-[90%] rounded-[20px] rounded-br-md border border-primary/35 bg-primary/10 px-3.5 py-2.5 text-sm text-foreground shadow-2xs">
                      <div className="mb-1.5 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                        <span className="inline-flex items-center gap-1.5 font-medium text-primary">
                          {isPendingEditable ? (
                            <Clock className="h-3 w-3 shrink-0" />
                          ) : (
                            <Loader2 className="h-3 w-3 shrink-0 animate-spin" />
                          )}
                          <span>
                            {isPendingEditable
                              ? pendingEditableIds.length > 1 && pendingRank >= 0
                                ? `排队第 ${pendingRank + 1} 条 · 待投递`
                                : '已暂存排队 · 待投递'
                              : cmd.status === 'claimed'
                                ? '本机已认领，等待执行...'
                                : '本机正在执行该指令...'}
                          </span>
                          {cmdMode ? (
                            <span className="rounded-full border border-primary/25 bg-background/70 px-1.5 py-0 text-[10px] text-muted-foreground">
                              {EXEC_MODE_LABELS[cmdMode] ?? cmdMode}
                            </span>
                          ) : null}
                        </span>

                        {isPendingEditable && !isEditingThis ? (
                          <div className="flex items-center gap-1">
                            <button
                              type="button"
                              onClick={() => handleStartEditPending(cmd)}
                              disabled={isCancelingThis}
                              aria-label="编辑排队指令"
                              className="inline-flex items-center gap-0.5 rounded-full border border-border/80 bg-background/85 px-2 py-0.5 text-[10px] font-medium text-foreground transition-colors hover:bg-secondary disabled:opacity-50"
                            >
                              <Pencil className="h-2.5 w-2.5" />
                              编辑
                            </button>
                            <button
                              type="button"
                              onClick={() => handleWithdrawPending(cmd.id)}
                              disabled={isCancelingThis || cancelPendingMutation.isPending}
                              aria-label="撤回排队指令"
                              className="inline-flex items-center gap-0.5 rounded-full border border-destructive/35 bg-destructive/10 px-2 py-0.5 text-[10px] font-medium text-destructive transition-colors hover:bg-destructive/15 disabled:opacity-50"
                            >
                              {isCancelingThis ? (
                                <Loader2 className="h-2.5 w-2.5 animate-spin" />
                              ) : (
                                <Trash2 className="h-2.5 w-2.5" />
                              )}
                              撤回
                            </button>
                          </div>
                        ) : null}
                      </div>

                      {isEditingThis ? (
                        <div className="space-y-2">
                          <Textarea
                            aria-label="编辑排队指令内容"
                            value={editingText}
                            onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) =>
                              setEditingText(e.target.value)
                            }
                            maxLength={20000}
                            rows={2}
                            disabled={updatePendingMutation.isPending}
                            className="min-h-14 resize-y rounded-xl border-border/80 bg-background text-base [@media(pointer:fine)]:text-sm"
                          />
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="inline-flex items-center rounded-full border border-border/75 bg-secondary/75 p-0.5">
                              {supportedModes.map((mode: ExecMode) => {
                                const active = editingMode === mode;
                                return (
                                  <button
                                    key={mode}
                                    type="button"
                                    aria-pressed={active}
                                    onClick={() => setEditingMode(mode)}
                                    className={`rounded-full px-2 py-0.5 text-[10px] font-medium transition-colors ${
                                      active
                                        ? 'bg-card text-foreground shadow-2xs'
                                        : 'text-muted-foreground hover:text-foreground'
                                    }`}
                                  >
                                    {EXEC_MODE_LABELS[mode]}
                                  </button>
                                );
                              })}
                            </div>
                            <div className="flex items-center gap-1.5">
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() => {
                                  localEditExitRef.current = editingCommandId;
                                  setEditingCommandId(null);
                                  setEditingText('');
                                }}
                                disabled={updatePendingMutation.isPending}
                                className="h-7 rounded-full px-2.5 text-xs"
                              >
                                <X className="h-3 w-3" />
                                取消
                              </Button>
                              <Button
                                size="sm"
                                onClick={handleSaveEditPending}
                                disabled={
                                  !editingText.trim() || updatePendingMutation.isPending
                                }
                                className="h-7 rounded-full px-3 text-xs"
                              >
                                {updatePendingMutation.isPending ? (
                                  <Loader2 className="h-3 w-3 animate-spin" />
                                ) : (
                                  <Check className="h-3 w-3" />
                                )}
                                保存
                              </Button>
                            </div>
                          </div>
                        </div>
                      ) : (
                        <p className="whitespace-pre-wrap break-words">
                          {cmd.payload.text ?? ''}
                        </p>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          ) : null}

          {isRunning && !streamingDraft ? (
            <div className="inline-flex items-center gap-2 rounded-full border border-primary/25 bg-primary/10 px-3.5 py-1.5 text-xs font-medium text-primary shadow-2xs">
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
              <span>处理中...</span>
            </div>
          ) : null}
        </div>

        {showScrollBottom ? (
          <div className="pointer-events-none absolute right-3.5 bottom-3.5 z-10">
            <Button
              variant="secondary"
              size="sm"
              className="pointer-events-auto h-8 rounded-full border border-border/80 bg-card/90 px-3 text-xs shadow-md backdrop-blur-md hover:bg-card"
              onClick={scrollToBottom}
            >
              <ArrowDown className="h-3.5 w-3.5" />
              最新消息
            </Button>
          </div>
        ) : null}
      </div>

      {pendingInteraction ? (
        <div className="mobile-landscape-interaction-wrap mobile-landscape-safe-x shrink-0 px-3 pt-2">
          <div className="mobile-landscape-interaction-card max-h-[55dvh] overflow-y-auto rounded-2xl border border-warning/40 bg-warning/10 p-3.5 shadow-sm">
            <div className="flex items-start gap-2.5">
              <div className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-warning/20 text-warning">
                <ShieldAlert className="h-4 w-4" />
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <p className="text-xs font-semibold leading-snug text-foreground">
                    {pendingInteraction.kind === 'permission'
                      ? '本机等待权限确认'
                      : '本机等待你选择'}
                    ：{pendingInteraction.title}
                  </p>
                  {pendingInteraction.questionProgress ? (
                    <Badge
                      variant="outline"
                      className="rounded-full border-warning/40 bg-warning/15 px-1.5 py-0 text-[10px] font-medium text-warning"
                    >
                      第 {pendingInteraction.questionProgress} 题
                    </Badge>
                  ) : null}
                  {isMultiSelectInteraction ? (
                    <Badge
                      variant="outline"
                      className="rounded-full border-primary/35 bg-primary/10 px-1.5 py-0 text-[10px] font-medium text-primary"
                    >
                      可多选
                    </Badge>
                  ) : null}
                </div>
                {pendingInteraction.detail ? (
                  <pre className="mt-2 max-h-28 overflow-x-auto whitespace-pre-wrap break-words rounded-xl border border-slate-800/60 bg-[#14171f] p-2.5 font-mono text-[11px] leading-relaxed text-slate-200">
                    {pendingInteraction.detail}
                  </pre>
                ) : null}

                {isInteractionSubmitted ? (
                  <p className="mt-2.5 inline-flex items-center gap-1.5 text-xs font-medium text-warning">
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                    已提交选择，等待本机响应...
                  </p>
                ) : isMultiSelectInteraction ? (
                  <div className="mt-3 space-y-2.5">
                    <div className="flex flex-col gap-1.5">
                      {selectableInteractionOptions.map((opt: InteractionOption) => {
                        const checked = selectedMultiOptionIds.includes(opt.id);
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            aria-pressed={checked}
                            disabled={!isHostOnline || respondMutation.isPending}
                            onClick={() => toggleMultiOption(opt.id)}
                            className={`flex w-full items-start gap-2 rounded-xl border px-3 py-2 text-left text-xs leading-snug transition-colors disabled:opacity-50 ${
                              checked
                                ? 'border-primary bg-primary/12 font-medium text-foreground'
                                : 'border-border/80 bg-background/80 text-foreground/90 hover:bg-secondary/60'
                            }`}
                          >
                            {checked ? (
                              <CheckSquare className="mt-0.5 h-3.5 w-3.5 shrink-0 text-primary" />
                            ) : (
                              <Square className="mt-0.5 h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                            )}
                            <span className="min-w-0 flex-1 break-words">{opt.label}</span>
                          </button>
                        );
                      })}
                    </div>

                    {showInteractionFreeText ? (
                      <Textarea
                        aria-label="其他自定义补充"
                        value={questionReplyText}
                        onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) =>
                          setQuestionReplyText(e.target.value)
                        }
                        disabled={!isHostOnline || respondMutation.isPending}
                        placeholder="其他 / 自定义补充（可选）..."
                        className="min-h-9 resize-none rounded-xl bg-background text-base [@media(pointer:fine)]:text-sm"
                        rows={1}
                      />
                    ) : null}

                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        size="sm"
                        disabled={
                          !isHostOnline ||
                          respondMutation.isPending ||
                          (selectedMultiOptionIds.length === 0 &&
                            !questionReplyText.trim())
                        }
                        onClick={() =>
                          handleInteractionSubmit(pendingInteraction.requestId, {
                            optionIds:
                              selectedMultiOptionIds.length > 0
                                ? selectedMultiOptionIds
                                : undefined,
                            text: questionReplyText.trim() || undefined,
                          })
                        }
                        className="h-8 rounded-full px-3.5 text-xs"
                      >
                        确认提交
                        {selectedMultiOptionIds.length > 0
                          ? `（已选 ${selectedMultiOptionIds.length} 项）`
                          : ''}
                      </Button>
                      {cancelInteractionOption ? (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={!isHostOnline || respondMutation.isPending}
                          onClick={() =>
                            handleInteractionSubmit(pendingInteraction.requestId, {
                              optionId: cancelInteractionOption.id,
                            })
                          }
                          className="h-8 rounded-full px-3.5 text-xs"
                        >
                          {cancelInteractionOption.label}
                        </Button>
                      ) : null}
                    </div>
                  </div>
                ) : (
                  <div className="mt-3 space-y-2.5">
                    {interactionOptions.length > 0 ? (
                      <div className="flex flex-wrap gap-2">
                        {interactionOptions.map((opt: InteractionOption) => {
                          const isReject = opt.kind?.includes('reject');
                          return (
                            <Button
                              key={opt.id}
                              size="sm"
                              variant={isReject ? 'outline' : 'default'}
                              disabled={!isHostOnline || respondMutation.isPending}
                              onClick={() =>
                                handleInteractionSubmit(pendingInteraction.requestId, {
                                  optionId: opt.id,
                                })
                              }
                              className="h-auto min-h-8 whitespace-normal rounded-2xl px-3.5 py-1.5 text-left text-xs leading-snug"
                            >
                              {opt.label}
                            </Button>
                          );
                        })}
                      </div>
                    ) : null}

                    {showInteractionFreeText ? (
                      <div className="flex items-end gap-2">
                        <Textarea
                          aria-label="回复提问内容"
                          value={questionReplyText}
                          onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) =>
                            setQuestionReplyText(e.target.value)
                          }
                          disabled={!isHostOnline || respondMutation.isPending}
                          placeholder={
                            interactionOptions.length > 0
                              ? '其他 / 自定义回复...'
                              : '输入回复...'
                          }
                          className="min-h-9 flex-1 resize-none rounded-xl bg-background text-base [@media(pointer:fine)]:text-sm"
                          rows={1}
                        />
                        <Button
                          size="sm"
                          className="h-9 rounded-xl px-3.5"
                          disabled={
                            !isHostOnline ||
                            !questionReplyText.trim() ||
                            respondMutation.isPending
                          }
                          onClick={() =>
                            handleInteractionSubmit(pendingInteraction.requestId, {
                              text: questionReplyText.trim(),
                            })
                          }
                        >
                          提交
                        </Button>
                      </div>
                    ) : null}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      ) : null}

      <footer className="mobile-landscape-footer mobile-landscape-safe-x shrink-0 border-t border-border/60 bg-background/90 px-3 pt-2.5 pb-[max(0.75rem,env(safe-area-inset-bottom))] backdrop-blur-md">
        {!isHostOnline ? (
          <div className="flex items-center justify-center gap-2 rounded-2xl border border-destructive/30 bg-destructive/8 px-3.5 py-2.5 text-xs font-medium text-destructive">
            <WifiOff className="h-4 w-4 shrink-0" />
            <span>本机守护进程当前离线，仅支持浏览已同步记录</span>
          </div>
        ) : !canSendPrompt ? (
          <div className="flex items-center justify-center gap-2 rounded-2xl border border-border/80 bg-secondary/60 px-3.5 py-2.5 text-xs font-medium text-muted-foreground">
            <Eye className="h-4 w-4 shrink-0 text-muted-foreground" />
            <span>
              该 {AGENT_TYPE_LABELS[session.agentType]} 会话当前为只读模式，本机未启用可遥控 CLI
            </span>
          </div>
        ) : (
          <div className="mobile-landscape-composer-stack space-y-2">
            <div className="mobile-landscape-mode-bar flex flex-wrap items-center justify-between gap-2 px-0.5 text-[11px]">
              <div
                role="group"
                aria-label="选择执行模式"
                className="inline-flex items-center rounded-full border border-border/75 bg-secondary/75 p-0.5"
              >
                {supportedModes.map((mode: ExecMode) => {
                  const isActive = effectiveExecMode === mode;
                  const isReadOnlyMode = mode === 'plan';
                  return (
                    <button
                      key={mode}
                      type="button"
                      aria-pressed={isActive}
                      onClick={() => setExecMode(mode)}
                      className={`inline-flex items-center gap-1 rounded-full px-2.5 py-1 text-[11px] font-medium transition-all ${
                        isActive
                          ? 'bg-card text-foreground shadow-2xs ring-1 ring-border/70'
                          : 'text-muted-foreground hover:text-foreground'
                      }`}
                    >
                      {isReadOnlyMode ? (
                        <Eye className="h-3 w-3 text-info" />
                      ) : (
                        <Code2 className="h-3 w-3 text-primary" />
                      )}
                      <span>{EXEC_MODE_LABELS[mode]}</span>
                    </button>
                  );
                })}
              </div>
              <span className="mobile-landscape-hide text-[11px] text-muted-foreground">
                {isRunning ? '执行中，发送后进入排队托盘（可编辑/撤回）' : '直连本机活跃会话'}
              </span>
            </div>

            <div className="mobile-landscape-input-box flex items-end gap-2 rounded-2xl border border-border/85 bg-card p-1.5 pl-3 shadow-xs transition-all focus-within:border-primary/50 focus-within:ring-2 focus-within:ring-primary/20">
              <Textarea
                aria-label="输入指令"
                value={inputText}
                onChange={(e: React.ChangeEvent<HTMLTextAreaElement>) =>
                  setInputText(e.target.value)
                }
                onKeyDown={handleKeyDown}
                onFocus={() => {
                  if (stickToBottomRef.current && listRef.current) {
                    listRef.current.scrollTop = listRef.current.scrollHeight;
                  }
                }}
                placeholder="输入指令..."
                className="mobile-landscape-textarea max-h-32 min-h-9 flex-1 resize-none border-0 bg-transparent px-0 py-1.5 text-base shadow-none focus-visible:ring-0 enabled:hover:border-0 dark:bg-transparent [@media(pointer:fine)]:text-sm"
                maxLength={20000}
                rows={1}
                disabled={sendPromptMutation.isPending}
              />
              <Button
                size="icon"
                aria-label="发送指令"
                data-ai-section-type="button"
                onClick={handleSend}
                disabled={!inputText.trim() || sendPromptMutation.isPending}
                className="mobile-landscape-send-btn h-9 w-9 shrink-0 rounded-xl shadow-xs transition-transform active:scale-95"
              >
                {sendPromptMutation.isPending ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <Send className="h-4 w-4" />
                )}
              </Button>
            </div>
          </div>
        )}
      </footer>
    </div>
  );
};

export default SessionPage;
